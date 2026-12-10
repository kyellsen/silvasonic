"""Unit tests for ``scripts/pull_images.py`` (R1 and R2)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import pull_images
import pytest
import yaml
from silvasonic.test_utils.containers import REDIS_IMAGE

from tests.e2e._browser import playwright_image

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = ROOT / "scripts"


def _done(
    cmd: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _independent_expected_images(root: Path) -> set[str]:
    """Independently scan Containerfiles under services/ and deploy/ plus test homes."""
    expected: set[str] = set()

    for base_name in ("services", "deploy"):
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        for cf in sorted(base_dir.rglob("Containerfile*")):
            if not cf.is_file():
                continue
            if cf.name != "Containerfile" and not cf.name.startswith("Containerfile."):
                continue
            stages: set[str] = set()
            for raw in cf.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                from_match = re.match(
                    r"^FROM\s+(?:--platform=\S+\s+)?(?P<img>\S+)(?:\s+AS\s+(?P<alias>\S+))?$",
                    line,
                    re.IGNORECASE,
                )
                if from_match is not None:
                    img = from_match.group("img")
                    if img.lower() != "scratch" and img.lower() not in stages:
                        expected.add(pull_images.normalize_image_ref(img))
                    alias = from_match.group("alias")
                    if alias:
                        stages.add(alias.lower())
                    continue
                copy_match = re.match(
                    r"^COPY\s+.*--from=(?P<src>\S+)",
                    line,
                    re.IGNORECASE,
                )
                if copy_match is not None:
                    src = copy_match.group("src")
                    if not src.isdigit() and src.lower() != "scratch" and src.lower() not in stages:
                        expected.add(pull_images.normalize_image_ref(src))

    # Test constants from their own homes (without duplicating any tag here).
    expected.add(pull_images.normalize_image_ref(REDIS_IMAGE))
    for rel, const_name in (
        ("services/processor/tests/integration/test_rclone_minio.py", "MINIO_IMAGE"),
        ("services/processor/tests/integration/test_rclone_sftp.py", "SFTP_IMAGE"),
    ):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == const_name for t in node.targets)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                expected.add(pull_images.normalize_image_ref(node.value.value))
                break
    expected.add(pull_images.normalize_image_ref(playwright_image()))
    return expected


def _assert_list_matches_sources(actual: list[str], expected: set[str]) -> None:
    actual_set = set(actual)
    missing = sorted(expected - actual_set)
    extra = sorted(actual_set - expected)
    assert not missing, f"pipeline image list is missing external image(s): {missing}"
    assert not extra, f"pipeline image list contains unreferenced image(s): {extra}"


def _code_string_constants(source: str) -> list[str]:
    """Return every string constant in ``source`` outside module, class and function docstrings."""
    tree = ast.parse(source)
    docstring_nodes: set[ast.Constant] = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node,
                ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
            )
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstring_nodes.add(first.value)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node not in docstring_nodes
    ]


def _hardcoded_image_refs(source: str, refs: Sequence[str]) -> list[str]:
    """Return every image ref from ``refs`` appearing in a non-docstring code string literal."""
    code_strings = _code_string_constants(source)
    return [ref for ref in refs if any(ref in literal for literal in code_strings)]


def _write_minimal_pipeline_tree(root: Path, containerfile_body: str) -> None:
    """Create a minimal synthetic repo tree suitable for ``pull_images.pipeline_images``."""
    demo = root / "services" / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    (demo / "Containerfile").write_text(containerfile_body, encoding="utf-8")

    for rel, const_name, value in (
        (
            "packages/test-utils/src/silvasonic/test_utils/containers.py",
            "REDIS_IMAGE",
            '"ghcr.io/example/cache:1.0"\n',
        ),
        (
            "services/processor/tests/integration/test_rclone_minio.py",
            "MINIO_IMAGE",
            '("cgr.dev/example/store"\n "@sha256:aaaa")\n',
        ),
        (
            "services/processor/tests/integration/test_rclone_sftp.py",
            "SFTP_IMAGE",
            '"example/sftp@sha256:bbbb"\n',
        ),
    ):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{const_name} = {value}", encoding="utf-8")

    pin = root / "web" / "scripts" / "e2e-container.mjs"
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_text(
        'const VERSION = "1.2.3";\n'
        "const IMAGE = `mcr.microsoft.com/playwright:v${VERSION}-noble@sha256:cccc`;\n",
        encoding="utf-8",
    )


@pytest.mark.unit
class TestPullImagesStdlibOnly:
    """``scripts/pull_images.py`` runs on host system Python using only the standard library."""

    def test_imports_only_standard_library_modules(self) -> None:
        source = (_SCRIPTS / "pull_images.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.add(node.module.split(".")[0])
        non_stdlib = sorted(imported - sys.stdlib_module_names)
        assert not non_stdlib, f"non-stdlib imports in scripts/pull_images.py: {non_stdlib}"

    def test_repeats_no_pinned_tag_or_digest_from_sources(self) -> None:
        source = (_SCRIPTS / "pull_images.py").read_text(encoding="utf-8")
        found = _hardcoded_image_refs(source, pull_images.pipeline_images(ROOT))
        assert not found, f"hardcoded image reference(s) found in pull_images.py: {found}"

    def test_hardcoded_image_guard_ignores_docstrings_and_catches_code_constants(self) -> None:
        refs = ["docker.io/library/alpine:3", "ghcr.io/example/tool:1.0"]
        prose_only = (
            '"""Example: docker.io/library/alpine:3.21."""\n'
            "class Helper:\n"
            '    """Mentions ghcr.io/example/tool:1.0 in class prose."""\n'
            "    def run(self) -> str:\n"
            '        """Uses docker.io/library/alpine:3 in a method docstring."""\n'
            '        return "ok"\n'
            "async def async_helper() -> None:\n"
            '    """Also names ghcr.io/example/tool:1.0."""\n'
            "    pass\n"
        )
        assert _hardcoded_image_refs(prose_only, refs) == []

        hardcoded_in_code = (
            '"""Docstring with no image."""\n'
            'DEFAULT = "docker.io/library/alpine:3"\n'
            "def cmd() -> list[str]:\n"
            '    return ["podman", "pull", "ghcr.io/example/tool:1.0"]\n'
        )
        assert _hardcoded_image_refs(hardcoded_in_code, refs) == refs

    def test_hardcoded_image_guard_allows_alpine_3_in_containerfile_of_temporary_tree(
        self, tmp_path: Path
    ) -> None:
        _write_minimal_pipeline_tree(tmp_path, "FROM docker.io/library/alpine:3\n")
        refs = pull_images.pipeline_images(tmp_path)
        assert "docker.io/library/alpine:3" in refs

        source = (_SCRIPTS / "pull_images.py").read_text(encoding="utf-8")
        assert _hardcoded_image_refs(source, refs) == []


@pytest.mark.unit
class TestPullBehavior:
    """Retries, configurable pauses, store skip, concurrency, error output and exit codes (R1)."""

    def test_skips_image_already_in_store(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 0)
            raise AssertionError(f"unexpected command: {cmd}")

        pauses: list[float] = []
        lines: list[str] = []
        with patch("pull_images.subprocess.run", side_effect=fake_run):
            result = pull_images.pull_image(
                "ghcr.io/example/stored:1.0",
                retry_delays=(5.0, 15.0),
                sleep=pauses.append,
                emit=lines.append,
            )

        assert result == pull_images.PullResult(
            image="ghcr.io/example/stored:1.0",
            ok=True,
            skipped=True,
            attempts=0,
        )
        assert calls == [["podman", "image", "exists", "ghcr.io/example/stored:1.0"]]
        assert pauses == []
        assert any("ghcr.io/example/stored:1.0" in line for line in lines)

    def test_retries_up_to_three_times_with_configured_pauses_and_prints_each_error(self) -> None:
        outcomes = [
            (125, "", "TLS handshake timeout"),
            (125, "", "Error: no stage or image found with that name"),
            (0, "abc123\n", ""),
        ]
        pull_calls = 0

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal pull_calls
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            if cmd[:2] == ["podman", "pull"]:
                code, stdout, stderr = outcomes[pull_calls]
                pull_calls += 1
                return _done(cmd, code, stdout=stdout, stderr=stderr)
            raise AssertionError(f"unexpected command: {cmd}")

        pauses: list[float] = []
        lines: list[str] = []
        image = "ghcr.io/example/flaky:2.0"
        with patch("pull_images.subprocess.run", side_effect=fake_run):
            result = pull_images.pull_image(
                image,
                attempts=3,
                retry_delays=(5.0, 15.0),
                sleep=pauses.append,
                emit=lines.append,
            )

        assert result.ok is True
        assert result.skipped is False
        assert result.attempts == 3
        assert pauses == [5.0, 15.0]
        joined = "\n".join(lines)
        assert f"{image}" in joined
        assert "TLS handshake timeout" in joined
        assert "no stage or image found with that name" in joined

    def test_zero_retry_delays_runs_without_sleeping(self) -> None:
        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            return _done(cmd, 125, stderr="transient registry error")

        pauses: list[float] = []
        with patch("pull_images.subprocess.run", side_effect=fake_run):
            result = pull_images.pull_image(
                "ghcr.io/example/down:1.0",
                attempts=3,
                retry_delays=(0.0, 0.0),
                sleep=pauses.append,
                emit=lambda _line: None,
            )

        assert result.ok is False
        assert result.attempts == 3
        assert pauses == []

    def test_pulls_several_images_concurrently(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            if cmd[:2] == ["podman", "pull"]:
                barrier.wait()
                return _done(cmd, 0)
            raise AssertionError(f"unexpected command: {cmd}")

        images = ["ghcr.io/example/one:1.0", "ghcr.io/example/two:2.0"]
        with patch("pull_images.subprocess.run", side_effect=fake_run):
            results = pull_images.pull_images(
                images,
                workers=2,
                retry_delays=(0.0, 0.0),
                emit=lambda _line: None,
            )

        assert [r.image for r in results] == images
        assert all(r.ok for r in results)

    def test_main_exits_one_naming_every_failed_image_and_each_attempt_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stored = "ghcr.io/example/stored:1"
        ok_after_retry = "ghcr.io/example/retry-ok:2"
        fail_a = "ghcr.io/example/fail-a:3"
        fail_b = "ghcr.io/example/fail-b:4"

        attempts_by_image: dict[str, int] = {}
        lock = threading.Lock()

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            image = cmd[-1]
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 0 if image == stored else 1)
            if cmd[:2] == ["podman", "pull"]:
                with lock:
                    n = attempts_by_image.get(image, 0) + 1
                    attempts_by_image[image] = n
                if image == ok_after_retry:
                    if n == 1:
                        return _done(cmd, 125, stderr="retryable reset")
                    return _done(cmd, 0)
                if image == fail_a:
                    return _done(cmd, 125, stderr=f"fail-a error #{n}")
                if image == fail_b:
                    return _done(cmd, 125, stdout="", stderr="")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("pull_images.subprocess.run", side_effect=fake_run):
            code = pull_images.main(
                [
                    "--retry-delays",
                    "0,0",
                    "--workers",
                    "4",
                    stored,
                    ok_after_retry,
                    fail_a,
                    fail_b,
                ]
            )

        assert code == 1
        captured = capsys.readouterr()
        assert attempts_by_image == {ok_after_retry: 2, fail_a: 3, fail_b: 3}
        # Every failed attempt error is printed alongside its image name.
        for n in (1, 2, 3):
            assert f"fail-a error #{n}" in captured.out
        assert "retryable reset" in captured.out
        assert fail_b in captured.out
        assert "no output" in captured.out
        # Final failure summary on stderr names every image that failed after its last attempt.
        assert fail_a in captured.err
        assert fail_b in captured.err
        assert stored not in captured.err
        assert ok_after_retry not in captured.err

    def test_main_exits_zero_only_when_all_images_are_in_store(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            return _done(cmd, 0)

        with patch("pull_images.subprocess.run", side_effect=fake_run):
            code = pull_images.main(
                ["--retry-delays", "0,0", "ghcr.io/example/a:1", "ghcr.io/example/b:2"]
            )

        assert code == 0
        assert capsys.readouterr().err == ""

    def test_timeout_once_then_success_exits_zero_after_two_attempts(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        image = "ghcr.io/example/stalled-once:1.0"
        seen_timeouts: list[object] = []
        pull_calls = 0

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal pull_calls
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            if cmd[:2] == ["podman", "pull"]:
                pull_calls += 1
                timeout = kwargs.get("timeout")
                seen_timeouts.append(timeout)
                if pull_calls == 1:
                    limit = timeout if isinstance(timeout, (int, float)) else 0
                    raise subprocess.TimeoutExpired(cmd, limit)
                return _done(cmd, 0)
            raise AssertionError(f"unexpected command: {cmd}")

        pauses: list[float] = []
        with patch("pull_images.subprocess.run", side_effect=fake_run):
            code = pull_images.main(
                ["--timeout", "120", "--retry-delays", "5,15", image],
                sleep=pauses.append,
            )

        assert code == 0
        assert pull_calls == 2
        assert seen_timeouts == [120.0, 120.0]
        assert pauses == [5.0]
        captured = capsys.readouterr()
        assert image in captured.out
        assert "timed out after 120 s" in captured.out
        assert captured.err == ""

    def test_three_timeouts_exit_one_and_name_image(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        image = "ghcr.io/example/stalled-always:1.0"
        seen_timeouts: list[object] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            if cmd[:2] == ["podman", "pull"]:
                timeout = kwargs.get("timeout")
                seen_timeouts.append(timeout)
                limit = timeout if isinstance(timeout, (int, float)) else 0
                raise subprocess.TimeoutExpired(cmd, limit)
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("pull_images.subprocess.run", side_effect=fake_run):
            code = pull_images.main(["--retry-delays", "0,0", image])

        assert code == 1
        assert seen_timeouts == [600, 600, 600]
        captured = capsys.readouterr()
        assert captured.out.count("timed out after 600 s") == 3
        assert image in captured.err

    def test_stalled_real_subprocess_is_killed_and_retried(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        counter_file = tmp_path / "attempts.txt"
        podman = bin_dir / "podman"
        podman.write_text(
            f"#!{sys.executable}\n"
            "import sys, time\n"
            "from pathlib import Path\n"
            f"counter = Path({str(counter_file)!r})\n"
            "if sys.argv[1:3] == ['image', 'exists']:\n"
            "    sys.exit(1)\n"
            "n = int(counter.read_text(encoding='utf-8')) if counter.exists() else 0\n"
            "counter.write_text(str(n + 1), encoding='utf-8')\n"
            "if n == 0:\n"
            "    time.sleep(30)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        podman.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        image = "ghcr.io/example/real-stall:1.0"
        started = time.monotonic()
        code = pull_images.main(
            ["--timeout", "0.15", "--heartbeat", "0", "--retry-delays", "0", image]
        )
        elapsed = time.monotonic() - started

        assert code == 0
        assert elapsed < 5.0
        assert counter_file.read_text(encoding="utf-8") == "2"
        captured = capsys.readouterr()
        assert "timed out after 0.15 s" in captured.out
        assert captured.err == ""

    def test_emits_progress_line_while_attempt_runs(self) -> None:
        image = "ghcr.io/example/slow-layer:1.0"
        release = threading.Event()
        lines: list[str] = []
        heartbeats: list[str] = []

        def collect(line: str) -> None:
            lines.append(line)
            if "still pulling" in line:
                heartbeats.append(line)
                if len(heartbeats) >= 2:
                    release.set()

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            assert release.wait(timeout=2.0), "expected periodic heartbeat lines while pull runs"
            return _done(cmd, 0)

        assert pull_images.DEFAULT_TIMEOUT_S == 600
        assert pull_images.DEFAULT_HEARTBEAT_S == 30

        with patch("pull_images.subprocess.run", side_effect=fake_run):
            result = pull_images.pull_image(
                image,
                timeout_s=10,
                heartbeat_s=0.02,
                retry_delays=(0.0,),
                emit=collect,
            )

        assert result.ok is True
        assert len(heartbeats) >= 2
        assert all(image in line for line in heartbeats)
        assert lines[-1].startswith(f"✓ {image}")

    @pytest.mark.parametrize(
        ("argv", "expected_error"),
        [
            (["--timeout", "0", "ghcr.io/example/a:1"], "--timeout must be > 0"),
            (["--timeout", "-5", "ghcr.io/example/a:1"], "--timeout must be > 0"),
            (["--heartbeat", "-1", "ghcr.io/example/a:1"], "--heartbeat must be >= 0"),
        ],
    )
    def test_cli_rejects_invalid_timeout_or_heartbeat(
        self,
        argv: list[str],
        expected_error: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            pull_images.main(argv)
        assert exc_info.value.code == 2
        assert expected_error in capsys.readouterr().err

    def test_default_retry_pauses_and_parallel_workers_are_held(self) -> None:
        assert pull_images.DEFAULT_RETRY_DELAYS
        assert pull_images.DEFAULT_RETRY_DELAYS == (5.0, 15.0)
        assert pull_images.DEFAULT_WORKERS > 1
        assert pull_images.DEFAULT_WORKERS == 4

        defaults = pull_images._build_parser().parse_args([])
        assert defaults.retry_delays == (5.0, 15.0)
        assert defaults.workers == 4

        # Verify the default retry delays are used when not overridden.
        attempts = 0

        def fake_retry_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal attempts
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            attempts += 1
            if attempts < 3:
                return _done(cmd, 125, stderr="transient error")
            return _done(cmd, 0)

        pauses: list[float] = []
        with patch("pull_images.subprocess.run", side_effect=fake_retry_run):
            result = pull_images.pull_image(
                "ghcr.io/example/default-pauses:1.0",
                sleep=pauses.append,
                emit=lambda _line: None,
            )
        assert result.ok is True
        assert pauses == [5.0, 15.0]

        # Verify default workers pull more than one image concurrently.
        barrier = threading.Barrier(2, timeout=2.0)

        def fake_parallel_run(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["podman", "image", "exists"]:
                return _done(cmd, 1)
            barrier.wait()
            return _done(cmd, 0)

        with patch("pull_images.subprocess.run", side_effect=fake_parallel_run):
            results = pull_images.pull_images(
                ["ghcr.io/example/default-par-1:1.0", "ghcr.io/example/default-par-2:1.0"],
                retry_delays=(0.0,),
                emit=lambda _line: None,
            )
        assert all(r.ok for r in results)


@pytest.mark.unit
class TestPipelineImageDiscovery:
    """The discovered image list matches every Containerfile and test constant (R2)."""

    def test_repo_pipeline_images_match_every_containerfile_and_test_home(self) -> None:
        discovered = pull_images.pipeline_images(ROOT)
        expected = _independent_expected_images(ROOT)
        _assert_list_matches_sources(discovered, expected)
        assert len(discovered) == len(set(discovered))

    def test_no_browser_omits_only_the_playwright_image(self) -> None:
        full = pull_images.pipeline_images(ROOT, include_browser=True)
        without_browser = pull_images.pipeline_images(ROOT, include_browser=False)
        assert set(full) - set(without_browser) == {playwright_image()}
        assert set(without_browser) < set(full)

    def test_guard_fails_when_containerfile_image_is_missing_or_extra_ref_present(self) -> None:
        discovered = pull_images.pipeline_images(ROOT)
        expected = _independent_expected_images(ROOT)

        with pytest.raises(AssertionError, match="missing external image"):
            _assert_list_matches_sources(discovered[:-1], expected)

        with pytest.raises(AssertionError, match="unreferenced image"):
            _assert_list_matches_sources([*discovered, "ghcr.io/example/stale:9.9"], expected)

    def test_discovers_containerfiles_under_both_services_and_deploy_and_skips_internal_stages(
        self, tmp_path: Path
    ) -> None:
        # Minimal synthetic repo tree with both services/ and deploy/ Containerfiles.
        (tmp_path / "services" / "demo").mkdir(parents=True)
        (tmp_path / "services" / "demo" / "Containerfile").write_text(
            "\n".join(
                [
                    "ARG BASE_TAG=3.21",
                    "FROM --platform=$BUILDPLATFORM alpine:${BASE_TAG} AS build",
                    "COPY --from=ghcr.io/example/builder:1.2 /tool /bin/tool",
                    "FROM docker.io/library/alpine:3.21 AS runtime",
                    "COPY --from=build /out /app",
                    "COPY --from=0 /meta /meta",
                    "FROM scratch AS empty",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (tmp_path / "deploy" / "edge").mkdir(parents=True)
        (tmp_path / "deploy" / "edge" / "Containerfile").write_text(
            "FROM example-org/proxy:4.5\n",
            encoding="utf-8",
        )

        # Minimal single-source test files matching TEST_IMAGE_CONSTANTS + Playwright pin.
        for rel, const_name, value in (
            (
                "packages/test-utils/src/silvasonic/test_utils/containers.py",
                "REDIS_IMAGE",
                '"ghcr.io/example/cache:1.0"\n',
            ),
            (
                "services/processor/tests/integration/test_rclone_minio.py",
                "MINIO_IMAGE",
                '("cgr.dev/example/store"\n "@sha256:aaaa")\n',
            ),
            (
                "services/processor/tests/integration/test_rclone_sftp.py",
                "SFTP_IMAGE",
                '"example/sftp@sha256:bbbb"\n',
            ),
        ):
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{const_name} = {value}", encoding="utf-8")

        pin = tmp_path / "web" / "scripts" / "e2e-container.mjs"
        pin.parent.mkdir(parents=True, exist_ok=True)
        pin.write_text(
            'const VERSION = "1.2.3";\n'
            "const IMAGE = `mcr.microsoft.com/playwright:v${VERSION}-noble@sha256:cccc`;\n",
            encoding="utf-8",
        )

        found = pull_images.pipeline_images(tmp_path)
        assert found == [
            "docker.io/example-org/proxy:4.5",
            "docker.io/library/alpine:3.21",
            "ghcr.io/example/builder:1.2",
            "ghcr.io/example/cache:1.0",
            "cgr.dev/example/store@sha256:aaaa",
            "docker.io/example/sftp@sha256:bbbb",
            "mcr.microsoft.com/playwright:v1.2.3-noble@sha256:cccc",
        ]

    def test_tokenize_fallback_reads_multiline_constant_when_ast_parse_fails(
        self, tmp_path: Path
    ) -> None:
        sample = tmp_path / "sample.py"
        sample.write_text(
            'MINIO_IMAGE = (\n    "cgr.dev/example/minio"\n    "@sha256:1234"\n)\n'
            "not valid grammar here =\n",
            encoding="utf-8",
        )
        value = pull_images.read_python_string_constant(sample, "MINIO_IMAGE")
        assert value == "cgr.dev/example/minio@sha256:1234"

    def test_cli_list_and_no_browser_flags(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert pull_images.main(["--list"], root=ROOT) == 0
        all_lines = capsys.readouterr().out.splitlines()
        assert all_lines == pull_images.pipeline_images(ROOT, include_browser=True)

        assert pull_images.main(["--no-browser", "--list"], root=ROOT) == 0
        no_browser_lines = capsys.readouterr().out.splitlines()
        assert no_browser_lines == pull_images.pipeline_images(ROOT, include_browser=False)

    def test_cli_rejects_empty_image_or_conflicting_no_browser(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            pull_images.main(["--no-browser", "ghcr.io/example/a:1"])
        assert exc_info.value.code == 2

        with pytest.raises(SystemExit) as exc_info:
            pull_images.main(["   "])
        assert exc_info.value.code == 2


def _workflow_command_lines(run_block: str) -> list[str]:
    """Return executable lines of a GitHub Actions ``run`` block without comments or blanks."""
    return [
        line.strip()
        for line in run_block.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


@pytest.mark.unit
class TestCiWorkflowPullSteps:
    """Both pull steps of ``.github/workflows/ci.yml`` delegate to ``scripts/pull_images.py``."""

    def test_pull_steps_use_pull_images_without_background_waits(self) -> None:
        workflow_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        workflow = yaml.safe_load(workflow_text)
        steps = {step["name"]: step for step in workflow["jobs"]["ci"]["steps"] if "name" in step}

        pre_pull = steps["Pre-pull Test Container Images"]
        browser_pull = steps["Pull the e2e browser image"]

        for step in (pre_pull, browser_pull):
            assert step.get("continue-on-error") in (None, False)
            assert "shell" not in step
            assert "|| true" not in step["run"]
            assert "set +e" not in step["run"]

        assert _workflow_command_lines(pre_pull["run"]) == [
            "python3 scripts/pull_images.py --no-browser"
        ]
        assert _workflow_command_lines(browser_pull["run"]) == [
            "image=$(uv run python tests/e2e/_browser.py)",
            'python3 scripts/pull_images.py "$image"',
            'df -h "$HOME"',
        ]
        assert "podman pull" not in workflow_text
        assert not re.search(r"^\s*wait\s*$", workflow_text, re.MULTILINE)
