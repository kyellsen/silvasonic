"""Unit tests for the stage Recorder Image Tests in scripts/ci.py.

The host's FFmpeg differs from the one a station records with (6.1 on the CI
runner, 9.0 on the workstation, 7.1 in the image), so a statement about
FFmpeg's behaviour is proven only in the image (testing.md §4). ``just ci``
therefore builds the Recorder Containerfile's ``test`` target after the
images and runs the Recorder's integration tests in it, without a network.
These tests hold the parts that keep that apart from the image a station
runs: the ``runtime`` stage is the last one, which compose and the deploy
playbook build without naming a target, and it never installs the test group.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import ci
import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CONTAINERFILE = _ROOT / ci.RECORDER_CONTAINERFILE


def _stages() -> list[tuple[str, str, str]]:
    """Each stage of the Recorder Containerfile: its base, its name, its body."""
    text = _CONTAINERFILE.read_text(encoding="utf-8")
    parts = re.split(r"^FROM\s+(\S+)\s+AS\s+(\S+)\s*$", text, flags=re.MULTILINE)
    return [(parts[i], parts[i + 1], parts[i + 2]) for i in range(1, len(parts), 3)]


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


@pytest.mark.unit
class TestTheImageAStationRuns:
    """A build without --target makes the runtime stage, and it holds no test code."""

    def test_the_runtime_stage_is_the_last_one(self) -> None:
        """Compose and the deploy playbook build the Containerfile's last stage."""
        assert [name for _, name, _ in _stages()][-1] == "runtime"

    def test_compose_and_the_playbook_name_no_other_target(self) -> None:
        compose = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))
        assert compose["services"]["recorder"]["build"].get("target", "runtime") == "runtime"
        playbook = (_ROOT / "deploy/prototype/station.yml").read_text(encoding="utf-8")
        assert "--target" not in playbook

    def test_test_and_runtime_share_one_base(self) -> None:
        """Same system, FFmpeg and sources: they differ only in what uv installs."""
        bases = {name: base for base, name, _ in _stages()}
        assert bases["test"] == bases["runtime"] == "base"

    def test_the_runtime_stage_installs_no_dependency_group(self) -> None:
        runtime = next(body for _, name, body in _stages() if name == "runtime")
        sync = next(line for line in runtime.splitlines() if "uv sync" in line)
        assert "--no-dev" in sync
        assert "--group" not in sync


@pytest.mark.unit
class TestTheStage:
    """Build the test target with this run's label, then run it without a network."""

    def test_builds_the_test_target_with_the_build_label(self, tmp_path: Path) -> None:
        build, _ = ci.recorder_image_test_commands("abc123", tmp_path)
        assert build[:4] == ["podman", "build", "--target", "test"]
        assert "org.silvasonic.build=abc123" in build
        assert build[build.index("--file") + 1] == ci.RECORDER_CONTAINERFILE

    def test_runs_without_a_network_and_leaves_the_redis_test_to_the_host(
        self, tmp_path: Path
    ) -> None:
        _, run = ci.recorder_image_test_commands("abc123", tmp_path)
        assert run[run.index("--network") + 1] == "none"
        ignored = [arg.removeprefix("--ignore=") for arg in run if arg.startswith("--ignore=")]
        assert ignored == ["services/recorder/tests/integration/test_recorder_lifecycle.py"]
        assert (_ROOT / ignored[0]).is_file(), "the test it leaves to the host was renamed"

    def test_comes_right_after_build_images(self) -> None:
        with (
            patch("ci.ensure_initialized"),
            patch("pipeline.run_pipeline", return_value=True) as pipeline,
        ):
            ci.main()
        labels = [label for label, _ in pipeline.call_args.kwargs["all_stages"]]
        assert labels[labels.index("Build Images") + 1] == "Recorder Image Tests"

    def test_a_failed_build_fails_the_stage_before_any_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(ci, "PROJECT_ROOT", tmp_path)
        with (
            patch("ci.subprocess.run", return_value=_done(1)),
            patch("ci.run_capped") as run,
            pytest.raises(SystemExit),
        ):
            ci._stage_recorder_image_tests()
        run.assert_not_called()

    def test_reports_the_skips_of_the_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(ci, "PROJECT_ROOT", tmp_path)

        def run_in_image(cmd: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            junit = tmp_path / ".tmp" / "recorder-image-tests" / "junit.xml"
            junit.write_text('<testsuites><testsuite tests="9" skipped="2"/></testsuites>')
            return _done(0)

        with (
            patch("ci.subprocess.run", return_value=_done(0)),
            patch("ci.run_capped", side_effect=run_in_image),
        ):
            assert ci._stage_recorder_image_tests() == 2
