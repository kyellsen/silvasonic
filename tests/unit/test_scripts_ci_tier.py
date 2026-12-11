"""Unit tests for scripts/ci_tier.py (CI tier selection for Full Pipeline).

Verifies every event-to-tier mapping, timestamp-ordered ``local-ci`` commit
status resolution, malformed payload handling, API failure fallback to ``full``,
``$GITHUB_OUTPUT`` emission, and single-line reason logging.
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


@pytest.mark.unit
class TestDecideTierTable:
    """Every row of the event-to-tier decision table."""

    def test_schedule_is_always_full(self) -> None:
        decision = ci_tier.decide_tier(
            "schedule",
            "refs/heads/main",
            True,
            [_status(state="success")],
        )
        assert decision.tier == "full"
        assert "schedule" in decision.reason.lower() or "nightly" in decision.reason.lower()

    def test_workflow_dispatch_is_always_full(self) -> None:
        decision = ci_tier.decide_tier(
            "workflow_dispatch",
            "refs/heads/main",
            True,
            [_status(state="success")],
        )
        assert decision.tier == "full"
        assert "workflow_dispatch" in decision.reason

    @pytest.mark.parametrize("ref", ["refs/tags/v0.9.4-rc.1", "refs/tags/v1.0.0"])
    def test_release_tag_push_is_always_full(self, ref: str) -> None:
        decision = ci_tier.decide_tier(
            "push",
            ref,
            False,
            [_status(state="success")],
        )
        assert decision.tier == "full"
        assert ref in decision.reason

    def test_push_to_main_is_fast(self) -> None:
        decision = ci_tier.decide_tier("push", "refs/heads/main", False, [])
        assert decision.tier == "fast"
        assert "main" in decision.reason

    @pytest.mark.parametrize("ref", ["refs/heads/feat/other", "refs/tags/not-a-release", ""])
    def test_push_to_unexpected_ref_falls_back_to_full(self, ref: str) -> None:
        decision = ci_tier.decide_tier("push", ref, False, [_status(state="success")])
        assert decision.tier == "full"

    def test_pull_request_docs_only_is_docs(self) -> None:
        decision = ci_tier.decide_tier("pull_request", "refs/pull/42/merge", True, [])
        assert decision.tier == "docs"
        assert "docs" in decision.reason.lower()

    def test_pull_request_docs_only_stays_docs_even_with_local_ci(self) -> None:
        decision = ci_tier.decide_tier(
            "pull_request",
            "refs/pull/42/merge",
            True,
            [_status(state="success")],
        )
        assert decision.tier == "docs"

    def test_pull_request_with_local_ci_success_is_fast(self) -> None:
        decision = ci_tier.decide_tier(
            "pull_request",
            "refs/pull/42/merge",
            False,
            [_status(state="success")],
        )
        assert decision.tier == "fast"
        assert "local-ci" in decision.reason

    def test_pull_request_without_statuses_is_full(self) -> None:
        decision = ci_tier.decide_tier("pull_request", "refs/pull/42/merge", False, [])
        assert decision.tier == "full"
        assert "local-ci" in decision.reason

    def test_unknown_event_falls_back_to_full(self) -> None:
        decision = ci_tier.decide_tier(
            "merge_group",
            "refs/heads/main",
            False,
            [_status(state="success")],
        )
        assert decision.tier == "full"

    def test_choose_tier_returns_tier_string(self) -> None:
        assert ci_tier.choose_tier("push", "refs/heads/main", False, []) == "fast"


@pytest.mark.unit
class TestCommitStatusResolution:
    """Status ordering by timestamp, context filtering, and malformed inputs."""

    @pytest.mark.parametrize("withdrawing_state", ["failure", "error", "pending"])
    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_newer_non_success_withdraws_earlier_success_in_either_list_order(
        self,
        withdrawing_state: str,
        reverse_order: bool,
    ) -> None:
        older_success = _status(state="success", created_at="2026-12-11T10:00:00Z")
        newer_bad = _status(state=withdrawing_state, created_at="2026-12-11T10:05:00Z")
        statuses = [newer_bad, older_success] if reverse_order else [older_success, newer_bad]

        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, statuses)
        assert decision.tier == "full"
        assert withdrawing_state in decision.reason

    @pytest.mark.parametrize("reverse_order", [False, True])
    def test_newer_success_overrides_earlier_failure_in_either_list_order(
        self,
        reverse_order: bool,
    ) -> None:
        older_failure = _status(state="failure", created_at="2026-12-11T10:00:00Z")
        newer_success = _status(state="success", created_at="2026-12-11T10:05:00Z")
        statuses = (
            [newer_success, older_failure] if reverse_order else [older_failure, newer_success]
        )

        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, statuses)
        assert decision.tier == "fast"

    def test_compares_timestamps_across_timezone_offsets_not_lexicographically(self) -> None:
        # 12:00:00+02:00 is 10:00:00Z (older), 11:00:00Z is newer despite smaller hour string.
        older_success = _status(state="success", created_at="2026-12-11T12:00:00+02:00")
        newer_failure = _status(state="failure", created_at="2026-12-11T11:00:00Z")

        decision = ci_tier.decide_tier(
            "pull_request",
            "refs/pull/7/merge",
            False,
            [older_success, newer_failure],
        )
        assert decision.tier == "full"

    def test_same_second_tie_uses_highest_id_when_available(self) -> None:
        ts = "2026-12-11T10:00:00Z"
        s1 = _status(state="success", created_at=ts, status_id=100)
        s2 = _status(state="failure", created_at=ts, status_id=101)

        assert ci_tier.choose_tier("pull_request", "refs/pull/7/merge", False, [s1, s2]) == "full"
        assert ci_tier.choose_tier("pull_request", "refs/pull/7/merge", False, [s2, s1]) == "full"

    def test_same_second_tie_without_ids_fails_closed_to_full(self) -> None:
        ts = "2026-12-11T10:00:00Z"
        s1 = _status(state="success", created_at=ts)
        s2 = _status(state="failure", created_at=ts)

        assert ci_tier.choose_tier("pull_request", "refs/pull/7/merge", False, [s1, s2]) == "full"
        assert ci_tier.choose_tier("pull_request", "refs/pull/7/merge", False, [s2, s1]) == "full"

    def test_success_of_another_context_only_stays_full(self) -> None:
        statuses = [
            _status(context="Full Pipeline (ci)", state="success"),
            _status(context="Station app (web gate)", state="success"),
            _status(context="local-ci-other", state="success"),
        ]
        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, statuses)
        assert decision.tier == "full"

    def test_other_context_failure_does_not_affect_local_ci_success(self) -> None:
        statuses = [
            _status(context="other-check", state="failure", created_at="2026-12-11T11:00:00Z"),
            _status(context="local-ci", state="success", created_at="2026-12-11T10:00:00Z"),
        ]
        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, statuses)
        assert decision.tier == "fast"

    def test_accepts_updated_at_when_created_at_is_absent(self) -> None:
        statuses = [
            {"context": "local-ci", "state": "success", "updated_at": "2026-12-11T10:00:00Z"}
        ]
        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, statuses)
        assert decision.tier == "fast"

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
    def test_malformed_statuses_payload_falls_back_to_full(self, malformed: object) -> None:
        decision = ci_tier.decide_tier("pull_request", "refs/pull/7/merge", False, malformed)
        assert decision.tier == "full"
        assert "malformed" in decision.reason.lower()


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
        assert first_req.full_url == (
            f"https://api.github.com/repos/org/repo/commits/{self._SHA}/statuses?per_page=100"
        )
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

    def test_raises_status_fetch_error_on_non_list_json(self) -> None:
        resp = _FakeHttpResponse(b'{"message": "Bad credentials"}')
        with (
            patch("ci_tier.urllib.request.urlopen", return_value=resp),
            pytest.raises(ci_tier.StatusFetchError, match="list"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")

    def test_rejects_cross_origin_pagination_link(self) -> None:
        resp = _FakeHttpResponse(
            b"[]",
            headers={"Link": '<https://evil.example/steal>; rel="next"'},
        )
        with (
            patch("ci_tier.urllib.request.urlopen", return_value=resp),
            pytest.raises(ci_tier.StatusFetchError, match="origin"),
        ):
            ci_tier.fetch_commit_statuses("org/repo", self._SHA, token="tok")

    def test_raises_status_fetch_error_when_pagination_exceeds_max_pages(self) -> None:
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
    """``main()`` writes ``tier=...`` to ``$GITHUB_OUTPUT`` and logs one reason line."""

    _SHA = "b" * 40

    def test_writes_github_output_and_single_reason_line_for_attested_pr(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        output_file = tmp_path / "github_output.txt"
        output_file.write_text("existing=1\n", encoding="utf-8")
        fetched: list[tuple[str, str, str | None, str]] = []

        def fake_fetcher(repo: str, sha: str, token: str | None, api_url: str) -> list[object]:
            fetched.append((repo, sha, token, api_url))
            return [_status(state="success")]

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "DOCS_ONLY": "false",
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        decision = ci_tier.main([], env=env, fetcher=fake_fetcher)

        assert decision.tier == "fast"
        assert fetched == [("org/silvasonic", self._SHA, "tok", ci_tier.DEFAULT_GITHUB_API_URL)]
        assert output_file.read_text(encoding="utf-8") == "existing=1\ntier=fast\n"

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert "fast" in lines[0]
        assert decision.reason in lines[0]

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
            "DOCS_ONLY": "false",
            "HEAD_SHA": self._SHA,
            "GITHUB_TOKEN": "fallback-tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        decision = ci_tier.main([], env=env, fetcher=fake_fetcher)

        assert decision.tier == "fast"
        assert tokens == ["fallback-tok"]

    def test_api_error_falls_back_to_full_with_reason_line(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        output_file = tmp_path / "github_output.txt"

        def failing_fetcher(_repo: str, _sha: str, _token: str | None, _api_url: str) -> object:
            raise ci_tier.StatusFetchError("HTTP 502 Bad Gateway")

        env = {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/12/merge",
            "GITHUB_REPOSITORY": "org/silvasonic",
            "DOCS_ONLY": "false",
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        decision = ci_tier.main([], env=env, fetcher=failing_fetcher)

        assert decision.tier == "full"
        assert output_file.read_text(encoding="utf-8") == "tier=full\n"

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert "full" in lines[0]
        assert "502" in lines[0]

    @pytest.mark.parametrize(
        "failure_kind",
        ["incomplete_read", "bad_status_line", "url_error", "timeout", "invalid_json"],
    )
    def test_broken_http_reads_and_transport_errors_through_main_fall_back_to_full(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        failure_kind: str,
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
            "DOCS_ONLY": "false",
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        with patch("ci_tier.urllib.request.urlopen", side_effect=fake_urlopen):
            decision = ci_tier.main([], env=env)

        assert decision.tier == "full"
        assert output_file.read_text(encoding="utf-8") == "tier=full\n"
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert "full" in lines[0]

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
            "DOCS_ONLY": "false",
            "HEAD_SHA": self._SHA,
            "GH_TOKEN": "tok",
            "GITHUB_OUTPUT": str(output_file),
        }
        decision = ci_tier.main([], env=env, fetcher=crashing_fetcher)

        assert decision.tier == "full"
        assert output_file.read_text(encoding="utf-8") == "tier=full\n"
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert "full" in lines[0]
        assert "unexpected transport crash" in lines[0]

    @pytest.mark.parametrize(
        ("event_name", "ref", "docs_only", "expected_tier"),
        [
            ("schedule", "refs/heads/main", "false", "full"),
            ("workflow_dispatch", "refs/heads/main", "false", "full"),
            ("push", "refs/tags/v0.9.4-rc.1", "false", "full"),
            ("push", "refs/heads/main", "false", "fast"),
            ("pull_request", "refs/pull/9/merge", "true", "docs"),
        ],
    )
    def test_skips_status_api_when_event_decides_tier_without_statuses(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        event_name: str,
        ref: str,
        docs_only: str,
        expected_tier: str,
    ) -> None:
        output_file = tmp_path / "github_output.txt"

        def must_not_be_called(*_args: object) -> object:
            raise AssertionError("status API must not be called for this event")

        env = {
            "GITHUB_EVENT_NAME": event_name,
            "GITHUB_REF": ref,
            "GITHUB_REPOSITORY": "org/silvasonic",
            "DOCS_ONLY": docs_only,
            "HEAD_SHA": "",
            "GITHUB_OUTPUT": str(output_file),
        }
        decision = ci_tier.main([], env=env, fetcher=must_not_be_called)

        assert decision.tier == expected_tier
        assert output_file.read_text(encoding="utf-8") == f"tier={expected_tier}\n"
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert expected_tier in lines[0]

    @pytest.mark.parametrize("github_output", [None, "", "   "])
    def test_missing_github_output_exits_non_zero(
        self,
        capsys: pytest.CaptureFixture[str],
        github_output: str | None,
    ) -> None:
        env: dict[str, str] = {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "DOCS_ONLY": "false",
        }
        if github_output is not None:
            env["GITHUB_OUTPUT"] = github_output

        with pytest.raises(SystemExit) as ended:
            ci_tier.main([], env=env)

        assert ended.value.code == 1
        assert "GITHUB_OUTPUT" in capsys.readouterr().err
