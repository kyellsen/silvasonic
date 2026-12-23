"""Unit tests for ``scripts/ci_tier.py`` (unified GitHub Actions CI tier planner).

Verifies:
- Every event-to-plan mapping (``workflow_dispatch``, ``v*`` tag push,
  ``push`` to ``main``, ``pull_request`` with path narrowing and ``local-ci``).
- Timestamp- and ID-ordered ``local-ci`` commit status resolution, malformed
  payload rejection, and fail-closed API error handling.
- Single planning step emitting all job outputs to ``$GITHUB_OUTPUT`` and one
  reason line to stdout.
"""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

import ci_tier
import pytest
import tiers


def _status(
    *,
    context: str = "local-ci",
    state: str = "success",
    created_at: str = "2026-12-11T10:00:00Z",
    status_id: int | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "context": context,
        "state": state,
        "created_at": created_at,
        "updated_at": created_at,
    }
    if status_id is not None:
        entry["id"] = status_id
    return entry


class _FakeHttpResponse:
    """Minimal context-manager HTTP response for testing urllib calls."""

    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._stream = io.BytesIO(body)
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def read(self) -> bytes:
        return self._stream.read()

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _selection_for(*paths: str) -> tiers.TierSelection:
    cfg = tiers.load_tiers_config()
    return tiers.select_tiers_for_paths(list(paths), cfg)


def _parse_outputs(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


@pytest.mark.unit
class TestPlanCiDecisions:
    """R5: unified planning decisions from event, ref, paths, and ``local-ci``."""

    _BASE = "1" * 40

    def test_workflow_dispatch_runs_everything_and_clears_tiers_base(self) -> None:
        plan = ci_tier.plan_ci(
            "workflow_dispatch",
            "refs/heads/main",
            pr_base_sha=self._BASE,
            statuses=[_status(state="success")],
        )
        assert plan.tiers_base == ""
        assert plan.all_selected is True
        assert plan.local_ci is False
        assert plan.run_unit is True
        assert plan.run_docs is True
        assert plan.run_full is True
        assert plan.run_web is True
        assert plan.run_rust is True
        assert plan.run_release is True
        assert plan.run_venv_proof is True
        assert plan.need_images is True
        assert plan.need_recorder is True
        assert plan.need_e2e is True

    @pytest.mark.parametrize("ref", ["refs/tags/v0.9.4-rc.1", "refs/tags/v1.0.0"])
    def test_release_tag_push_runs_everything_ignoring_local_ci(self, ref: str) -> None:
        plan = ci_tier.plan_ci(
            "push",
            ref,
            push_before_sha=self._BASE,
            statuses=[_status(state="success")],
        )
        assert plan.tiers_base == ""
        assert plan.all_selected is True
        assert plan.run_full is True
        assert plan.run_web is True
        assert plan.run_rust is True
        assert plan.run_release is True
        assert plan.run_venv_proof is True

    def test_pr_docs_only_skips_full_web_rust_release_and_venv_proof(self) -> None:
        plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for("README.md", "docs/development/testing.md"),
            statuses=[],
        )
        assert plan.tiers_base == self._BASE
        assert plan.run_docs is True
        assert plan.run_unit is True
        assert plan.run_full is False
        assert plan.run_web is False
        assert plan.run_rust is False
        assert plan.run_release is False
        assert plan.run_venv_proof is False
        assert plan.need_images is False
        assert plan.need_recorder is False
        assert plan.need_e2e is False

    def test_pr_web_only_without_local_ci_runs_web_smoke_and_e2e_without_rust_or_release(
        self,
    ) -> None:
        plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for(
                "web/src/lib/fleet/ConsoleHeader.svelte", "web/e2e/fleet.spec.ts"
            ),
            statuses=[],
        )
        assert plan.run_web is True
        assert plan.run_full is True
        assert plan.need_images is True  # smoke tests the built fleet server image
        assert plan.need_e2e is True
        assert plan.need_recorder is True  # smoke tier includes native recorder smoke tests
        assert plan.run_rust is False
        assert plan.run_release is False
        assert plan.run_venv_proof is False

    def test_e2e_only_selection_needs_no_built_images(self) -> None:
        e2e_only = tiers.TierSelection(
            tiers=frozenset({"unit", "e2e"}),
            all_selected=False,
            reason="synthetic e2e-only selection",
        )
        plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=e2e_only,
            statuses=[],
        )
        assert plan.run_full is True
        assert plan.need_e2e is True
        assert plan.need_images is False
        assert plan.need_recorder is False

    def test_pr_web_only_with_local_ci_skips_full_job_but_runs_web_gate(self) -> None:
        plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for("web/src/lib/fleet/ConsoleHeader.svelte"),
            statuses=[_status(state="success")],
        )
        assert plan.local_ci is True
        assert plan.run_web is True
        assert plan.run_full is False
        assert plan.run_rust is False
        assert plan.run_release is False
        assert plan.run_venv_proof is False

    @pytest.mark.parametrize(
        "changed_path",
        [
            "crates/silvasonic-dsp/src/spectrogram.rs",
            "deploy/native/install.py",
            "services/api/src/silvasonic/api/app.py",
            "docs/api/openapi.yaml",
            "web/src/lib/api/fleet-schema.d.ts",
        ],
    )
    def test_pr_default_and_always_full_paths_run_every_job(self, changed_path: str) -> None:
        plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for(changed_path),
            statuses=[],
        )
        assert plan.all_selected is True
        assert plan.run_unit is True
        assert plan.run_full is True
        assert plan.run_web is True
        assert plan.run_rust is True
        assert plan.run_release is True
        assert plan.run_venv_proof is True
        assert plan.need_images is True
        assert plan.need_recorder is True
        assert plan.need_e2e is True

    def test_smoke_without_e2e_still_builds_the_web_app(self) -> None:
        """Native smoke serves ``web/build`` through Caddy, with or without the e2e tier."""
        for selected, expected in (({"smoke"}, True), ({"e2e"}, True), ({"system"}, False)):
            plan = ci_tier.plan_ci(
                "pull_request",
                "refs/pull/42/merge",
                pr_base_sha=self._BASE,
                selection=tiers.TierSelection(
                    tiers=frozenset({"unit", *selected}), all_selected=False, reason="synthetic"
                ),
                statuses=[],
            )
            assert plan.need_web_build is expected, selected
            assert plan.github_outputs()["need_web_build"] == str(expected).lower()

    def test_push_to_main_narrows_by_before_sha_and_ignores_local_ci(self) -> None:
        plan = ci_tier.plan_ci(
            "push",
            "refs/heads/main",
            push_before_sha=self._BASE,
            selection=_selection_for("web/src/App.svelte"),
            statuses=[_status(state="success")],
        )
        assert plan.tiers_base == self._BASE
        assert plan.local_ci is False
        assert plan.run_web is True
        assert plan.run_full is True
        assert plan.run_rust is False
        assert plan.run_release is True
        assert plan.run_venv_proof is False

    @pytest.mark.parametrize(
        "changed_path",
        [
            "web/src/routes/+page.svelte",
            "docs/index.md",
            "README.md",
        ],
    )
    def test_push_to_main_always_runs_release_even_without_bundle_paths(
        self, changed_path: str
    ) -> None:
        """Every main commit needs a release tarball for scripts/fetch_release.py."""
        main_plan = ci_tier.plan_ci(
            "push",
            "refs/heads/main",
            push_before_sha=self._BASE,
            selection=_selection_for(changed_path),
            statuses=[],
        )
        assert main_plan.run_release is True

        pr_plan = ci_tier.plan_ci(
            "pull_request",
            "refs/pull/42/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for(changed_path),
            statuses=[],
        )
        assert pr_plan.run_release is False

    def test_unknown_event_fails_closed_to_everything(self) -> None:
        plan = ci_tier.plan_ci(
            "merge_group",
            "refs/heads/main",
            statuses=[_status(state="success")],
        )
        assert plan.all_selected is True
        assert plan.run_full is True
        assert plan.run_web is True
        assert plan.run_rust is True
        assert plan.run_release is True
        assert plan.run_venv_proof is True


@pytest.mark.unit
class TestCommitStatusResolution:
    """Timestamp/ID ordering, context filtering, and malformed status handling."""

    _BASE = "1" * 40

    def _pr_plan(self, statuses: object) -> ci_tier.PlanDecision:
        return ci_tier.plan_ci(
            "pull_request",
            "refs/pull/7/merge",
            pr_base_sha=self._BASE,
            selection=_selection_for("services/api/src/silvasonic/api/app.py"),
            statuses=statuses,
        )

    @pytest.mark.parametrize("withdrawing_state", ["failure", "error", "pending"])
    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_newer_non_success_withdraws_earlier_success(
        self, withdrawing_state: str, reverse_order: bool
    ) -> None:
        older = _status(state="success", created_at="2026-12-11T10:00:00Z")
        newer = _status(state=withdrawing_state, created_at="2026-12-11T10:05:00Z")
        statuses = [newer, older] if reverse_order else [older, newer]
        plan = self._pr_plan(statuses)
        assert plan.local_ci is False
        assert plan.run_full is True
        assert withdrawing_state in plan.reason

    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_newer_success_overrides_earlier_failure(self, reverse_order: bool) -> None:
        older = _status(state="failure", created_at="2026-12-11T10:00:00Z")
        newer = _status(state="success", created_at="2026-12-11T10:05:00Z")
        statuses = [newer, older] if reverse_order else [older, newer]
        plan = self._pr_plan(statuses)
        assert plan.local_ci is True
        assert plan.run_full is False

    def test_compares_timestamps_across_timezone_offsets(self) -> None:
        older = _status(state="success", created_at="2026-12-11T12:00:00+02:00")
        newer = _status(state="failure", created_at="2026-12-11T11:00:00Z")
        plan = self._pr_plan([older, newer])
        assert plan.local_ci is False
        assert plan.run_full is True

    def test_same_second_tie_uses_highest_id_and_without_ids_fails_closed(self) -> None:
        ts = "2026-12-11T10:00:00Z"
        s1 = _status(state="success", created_at=ts, status_id=100)
        s2 = _status(state="failure", created_at=ts, status_id=101)
        assert self._pr_plan([s1, s2]).local_ci is False
        assert self._pr_plan([s2, s1]).local_ci is False

        u1 = _status(state="success", created_at=ts)
        u2 = _status(state="failure", created_at=ts)
        assert self._pr_plan([u1, u2]).local_ci is False
        assert self._pr_plan([u2, u1]).local_ci is False

    def test_ignores_other_contexts(self) -> None:
        statuses = [
            _status(context="Full Pipeline (ci)", state="success"),
            _status(context="local-ci-other", state="success"),
        ]
        assert self._pr_plan(statuses).local_ci is False

        mixed = [
            _status(context="other-check", state="failure", created_at="2026-12-11T11:00:00Z"),
            _status(context="local-ci", state="success", created_at="2026-12-11T10:00:00Z"),
        ]
        assert self._pr_plan(mixed).local_ci is True

    def test_accepts_updated_at_when_created_at_is_absent(self) -> None:
        statuses = [
            {"context": "local-ci", "state": "success", "updated_at": "2026-12-11T10:00:00Z"}
        ]
        assert self._pr_plan(statuses).local_ci is True

    @pytest.mark.parametrize(
        "malformed",
        [
            None,
            "not-a-list",
            123,
            {"message": "Not Found"},
            ["not-a-dict"],
            [None],
            [{}],
            [{"context": 42, "state": "success", "created_at": "2026-12-11T10:00:00Z"}],
            [{"context": "local-ci", "state": 42, "created_at": "2026-12-11T10:00:00Z"}],
            [{"context": "local-ci", "state": "success"}],
            [{"context": "local-ci", "state": "success", "created_at": "not-a-date"}],
            [{"context": "local-ci", "state": "success", "created_at": "2026-12-11T10:00:00"}],
            [_status(state="success"), "corrupt-entry"],
        ],
    )
    def test_malformed_statuses_payload_fails_closed(self, malformed: object) -> None:
        plan = self._pr_plan(malformed)
        assert plan.local_ci is False
        assert plan.run_full is True
        assert "malformed" in plan.reason.lower()


@pytest.mark.unit
class TestFetchCommitStatuses:
    """Fetching commit statuses from the GitHub REST API via urllib."""

    _SHA = "a" * 40

    def test_fetches_paginated_statuses_with_auth_header(self) -> None:
        page1 = [_status(context="other", state="success")]
        page2 = [_status(context="local-ci", state="success")]
        seen_requests: list[Any] = []

        responses = [
            _FakeHttpResponse(
                json.dumps(page1).encode("utf-8"),
                headers={
                    "Link": (
                        f"<https://api.github.com/repos/org/repo/commits/{self._SHA}/statuses"
                        '?per_page=100&page=2>; rel="next"'
                    )
                },
            ),
            _FakeHttpResponse(json.dumps(page2).encode("utf-8")),
        ]

        def fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeHttpResponse:
            seen_requests.append((req, timeout))
            return responses.pop(0)

        with patch("ci_tier.urllib.request.urlopen", side_effect=fake_urlopen):
            got = ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="secret-token")

        assert got == [*page1, *page2]
        assert len(seen_requests) == 2
        first_req, _ = seen_requests[0]
        assert first_req.get_header("Authorization") == "Bearer secret-token"

    def test_raises_status_fetch_error_on_http_failure(self) -> None:
        err = urllib.error.HTTPError(
            url="https://api.github.com/repos/org/repo/commits/x/statuses",
            code=403,
            msg="Forbidden",
            hdrs=Message(),
            fp=None,
        )
        with (
            patch("ci_tier.urllib.request.urlopen", side_effect=err),
            pytest.raises(ci_tier.StatusFetchError, match="403"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")

    def test_rejects_cross_origin_pagination_and_non_list_json(self) -> None:
        resp_obj = _FakeHttpResponse(b'{"message": "Bad credentials"}')
        with (
            patch("ci_tier.urllib.request.urlopen", return_value=resp_obj),
            pytest.raises(ci_tier.StatusFetchError, match="list"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")

        resp_evil = _FakeHttpResponse(
            b"[]",
            headers={"Link": '<https://evil.example/steal>; rel="next"'},
        )
        with (
            patch("ci_tier.urllib.request.urlopen", return_value=resp_evil),
            pytest.raises(ci_tier.StatusFetchError, match="origin"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")

    def test_raises_when_pagination_exceeds_max_pages(self) -> None:
        page_num = 0

        def always_next(*_args: object, **_kwargs: object) -> _FakeHttpResponse:
            nonlocal page_num
            page_num += 1
            body = json.dumps([_status(state="success")]).encode("utf-8")
            next_url = (
                f"https://api.github.com/repos/org/repo/commits/{self._SHA}/statuses"
                f"?per_page=100&page={page_num + 1}"
            )
            return _FakeHttpResponse(body, headers={"Link": f'<{next_url}>; rel="next"'})

        with (
            patch("ci_tier.urllib.request.urlopen", side_effect=always_next),
            pytest.raises(ci_tier.StatusFetchError, match="pages"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")
        assert page_num == ci_tier.MAX_STATUS_PAGES

    @pytest.mark.parametrize(
        ("repo", "sha"),
        [
            ("", "a" * 40),
            ("not-a-repo", "a" * 40),
            ("org/repo", ""),
            ("org/repo", "shortsha"),
            ("org/repo", "../etc/passwd"),
        ],
    )
    def test_rejects_invalid_repo_or_sha(self, repo: str, sha: str) -> None:
        with pytest.raises(ci_tier.StatusFetchError):
            ci_tier.fetch_commit_statuses(repo, sha)


@pytest.mark.unit
class TestMainCli:
    """``main()`` writes all planning outputs to ``$GITHUB_OUTPUT`` and logs one line."""

    _SHA = "b" * 40
    _BASE = "c" * 40

    def test_writes_outputs_for_attested_pr(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        output_file = tmp_path / "github_output.txt"
        fetched: list[tuple[str, str, str | None, str]] = []

        def fake_fetcher(repo: str, sha: str, token: str | None, api_url: str) -> list[object]:
            fetched.append((repo, sha, token, api_url))
            return [_status(state="success")]

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "PR_BASE_SHA": self._BASE,
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        with patch.object(tiers, "changed_paths", return_value=("web/src/App.svelte",)):
            plan = ci_tier.main([], env=env, fetcher=fake_fetcher)

        assert plan.local_ci is True
        assert plan.run_full is False
        assert plan.run_web is True
        assert fetched == [("org/silvasonic", self._SHA, "tok", ci_tier.DEFAULT_GITHUB_API_URL)]
        outputs = _parse_outputs(output_file)
        assert outputs["tiers_base"] == self._BASE
        assert outputs["local_ci"] == "true"
        assert outputs["run_full"] == "false"
        assert outputs["run_web"] == "true"
        assert outputs["run_rust"] == "false"
        assert outputs["run_release"] == "false"
        assert outputs["run_venv_proof"] == "false"
        assert len(capsys.readouterr().out.splitlines()) == 1

    def test_skips_status_api_when_no_full_tiers_are_selected(self, tmp_path: Path) -> None:
        output_file = tmp_path / "github_output.txt"

        def must_not_be_called(*_args: object) -> object:
            raise AssertionError("status API must not be called when full tiers are empty")

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "PR_BASE_SHA": self._BASE,
            "HEAD_SHA": self._SHA,
            "GITHUB_OUTPUT": str(output_file),
        }
        with patch.object(tiers, "changed_paths", return_value=("docs/development/testing.md",)):
            plan = ci_tier.main([], env=env, fetcher=must_not_be_called)

        assert plan.run_unit is True
        assert plan.run_docs is True
        assert plan.run_release is False
        assert plan.run_full is False

    @pytest.mark.parametrize(
        "failure_kind",
        ["incomplete_read", "bad_status_line", "url_error", "timeout", "invalid_json"],
    )
    def test_transport_errors_fail_closed_to_run_full(
        self, tmp_path: Path, failure_kind: str
    ) -> None:
        class _TruncatedResponse(_FakeHttpResponse):
            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"[", 499)

        def fake_urlopen(*_args: object, **_kwargs: object) -> _FakeHttpResponse:
            if failure_kind == "incomplete_read":
                return _TruncatedResponse(b"")
            if failure_kind == "bad_status_line":
                raise http.client.BadStatusLine("not http")
            if failure_kind == "url_error":
                raise urllib.error.URLError("connection refused")
            if failure_kind == "timeout":
                raise TimeoutError("read timed out")
            return _FakeHttpResponse(b"{not valid json")

        output_file = tmp_path / f"github_output_{failure_kind}.txt"
        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "PR_BASE_SHA": self._BASE,
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        with (
            patch.object(tiers, "changed_paths", return_value=("services/api/src/a.py",)),
            patch("ci_tier.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            plan = ci_tier.main([], env=env)

        assert plan.local_ci is False
        assert plan.run_full is True
        assert _parse_outputs(output_file)["run_full"] == "true"

    def test_falls_back_to_github_token_when_gh_token_is_unset(self, tmp_path: Path) -> None:
        output_file = tmp_path / "github_output.txt"
        tokens: list[str | None] = []

        def fake_fetcher(_repo: str, _sha: str, token: str | None, _api_url: str) -> list[object]:
            tokens.append(token)
            return [_status(state="success")]

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "PR_BASE_SHA": self._BASE,
            "HEAD_SHA": self._SHA,
            "GITHUB_TOKEN": "fallback-tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        with patch.object(tiers, "changed_paths", return_value=("services/api/src/a.py",)):
            plan = ci_tier.main([], env=env, fetcher=fake_fetcher)

        assert plan.local_ci is True
        assert plan.run_full is False
        assert tokens == ["fallback-tok"]

    def test_unexpected_exception_from_fetcher_falls_back_to_full(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        output_file = tmp_path / "github_output.txt"

        def crashing_fetcher(_repo: str, _sha: str, _token: str | None, _api_url: str) -> object:
            raise RuntimeError("unexpected transport crash")

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "PR_BASE_SHA": self._BASE,
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        with patch.object(tiers, "changed_paths", return_value=("services/api/src/a.py",)):
            plan = ci_tier.main([], env=env, fetcher=crashing_fetcher)

        assert plan.local_ci is False
        assert plan.run_full is True
        assert _parse_outputs(output_file)["run_full"] == "true"
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert "unexpected transport crash" in lines[0]

    @pytest.mark.parametrize("github_output", [None, "", "   "])
    def test_missing_github_output_exits_non_zero(
        self, capsys: pytest.CaptureFixture[str], github_output: str | None
    ) -> None:
        env: dict[str, str] = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main",
        }
        if github_output is not None:
            env["GITHUB_OUTPUT"] = github_output

        with pytest.raises(SystemExit) as ended:
            ci_tier.main([], env=env)

        assert ended.value.code == 1
        assert "GITHUB_OUTPUT" in capsys.readouterr().err
