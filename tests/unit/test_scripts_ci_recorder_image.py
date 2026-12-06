"""Unit tests for the stage Recorder Image Tests in scripts/ci.py.

The host's FFmpeg differs from the one a station records with (6.1 on the CI
runner, 9.0 on the workstation, 7.1 in the image), so a statement about
FFmpeg's behaviour is proven only in the image (testing.md §4). ``just ci``
therefore builds the Recorder Containerfile's ``test`` target after the
images and runs the Recorder's integration tests in it, without a network.
These tests hold the parts that keep that apart from the image a station
runs (the ``runtime`` stage is the last one, which every builder builds
without naming a target, and it installs nothing for tests) and what the
stage proves: the image's FFmpeg, every test run, none skipped, and no
container left behind.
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

#: What would put test code into the runtime stage.
_NOT_IN_RUNTIME = ("--group", "--all-groups", "--only-group", "--extra", "--dev", "pip install")


def _stages() -> list[tuple[str, str, str]]:
    """Each stage of the Recorder Containerfile: its base, its name (or ""), its body.

    Every FROM line counts, in any case, with or without ``--platform`` or a name.
    """
    text = _CONTAINERFILE.read_text(encoding="utf-8")
    pattern = r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?\s*$"
    parts = re.split(pattern, text, flags=re.MULTILINE | re.IGNORECASE)
    return [(parts[i], parts[i + 1] or "", parts[i + 2]) for i in range(1, len(parts), 3)]


def _done(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.mark.unit
class TestTheImageAStationRuns:
    """A build without --target makes the runtime stage, and it holds no test code."""

    def test_the_runtime_stage_is_the_last_one(self) -> None:
        """Every builder builds the Containerfile's last stage."""
        assert [name.lower() for _, name, _ in _stages()][-1] == "runtime"

    def test_no_builder_names_a_target(self) -> None:
        compose = yaml.safe_load((_ROOT / "compose.yml").read_text(encoding="utf-8"))
        assert compose["services"]["recorder"]["build"].get("target", "runtime") == "runtime"
        builders = ["deploy/prototype/station.yml", "scripts/build.py"]
        builders += [".github/workflows/arm64-build.yml"]
        for builder in builders:
            assert "--target" not in (_ROOT / builder).read_text(encoding="utf-8"), builder

    def test_test_and_runtime_share_one_base(self) -> None:
        """Same system, FFmpeg and sources: they differ only in what uv installs."""
        bases = {name: base for base, name, _ in _stages()}
        assert bases["test"] == bases["runtime"] == "base"

    def test_the_runtime_stage_installs_nothing_for_tests(self) -> None:
        runtime = next(body for _, name, body in _stages() if name == "runtime")
        sync = next(line for line in runtime.splitlines() if "uv sync" in line)
        assert "--no-dev" in sync
        found = [word for word in _NOT_IN_RUNTIME if word in runtime]
        assert not found, f"the runtime stage installs test code: {found}"
        assert "--from=test" not in runtime


@pytest.mark.unit
class TestTheCommands:
    """Build the test target with this run's label, then run it capped and without a network."""

    def test_builds_the_test_target_with_the_build_label(self) -> None:
        build = ci.recorder_test_build_command("abc123")
        assert build[:4] == ["podman", "build", "--target", "test"]
        assert "org.silvasonic.build=abc123" in build
        assert build[build.index("--file") + 1] == ci.RECORDER_CONTAINERFILE

    def test_runs_without_a_network_and_leaves_the_redis_test_to_the_host(
        self, tmp_path: Path
    ) -> None:
        run = ci.recorder_test_run_command(tmp_path, "8G")
        assert run[run.index("--network") + 1] == "none"
        ignored = [arg.removeprefix("--ignore=") for arg in run if arg.startswith("--ignore=")]
        assert ignored == ["services/recorder/tests/integration/test_recorder_lifecycle.py"]
        assert (_ROOT / ignored[0]).is_file(), "the test it leaves to the host was renamed"

    def test_the_container_is_named_capped_and_has_an_init(self, tmp_path: Path) -> None:
        run = ci.recorder_test_run_command(tmp_path, "8G")
        assert run[run.index("--name") + 1] == ci.RECORDER_TEST_CONTAINER
        assert run[run.index("--memory") + 1] == run[run.index("--memory-swap") + 1] == "8G"
        assert "--pids-limit" in run
        assert "--init" in run
        assert "--pull=never" in run

    def test_an_infinite_cap_sets_no_memory_limit(self, tmp_path: Path) -> None:
        assert "--memory" not in ci.recorder_test_run_command(tmp_path, "infinity")


class _Podman:
    """A stand-in for ``subprocess.run`` of podman: build, ``ffmpeg -version``, rm."""

    def __init__(self, *, build: int = 0, ffmpeg: tuple[str, str] = ("7.1", "7.1")) -> None:
        self.build, self.calls = build, []
        self.ffmpeg = {"a": ffmpeg[0], "b": ffmpeg[1]}

    def __call__(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[1] == "build":
            return _done(self.build)
        if "ffmpeg" in cmd:
            version = self.ffmpeg["a" if ci.RECORDER_IMAGE in cmd else "b"]
            return _done(0, f"ffmpeg version {version}\n...")
        return _done(0)

    @property
    def removed(self) -> bool:
        return any(cmd[1] == "rm" and ci.RECORDER_TEST_CONTAINER in cmd for cmd in self.calls)


@pytest.mark.unit
class TestTheStage:
    """What fails the stage, and that it never leaves its container behind."""

    @pytest.fixture(autouse=True)
    def _root(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(ci, "PROJECT_ROOT", tmp_path)
        self.junit = tmp_path / ".tmp" / "recorder-image-tests" / "junit.xml"

    def _report(self, *cases: str) -> None:
        self.junit.write_text(f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>")

    def test_comes_right_after_build_images(self) -> None:
        with (
            patch("ci.ensure_initialized"),
            patch("pipeline.run_pipeline", return_value=True) as pipeline,
        ):
            ci.main()
        labels = [label for label, _ in pipeline.call_args.kwargs["all_stages"]]
        assert labels[labels.index("Build Images") + 1] == "Recorder Image Tests"

    def test_a_failed_build_fails_the_stage_before_any_run(self) -> None:
        with (
            patch("ci.subprocess.run", side_effect=_Podman(build=1)),
            patch("ci.run_capped") as run,
            pytest.raises(SystemExit),
        ):
            ci._stage_recorder_image_tests()
        run.assert_not_called()

    def test_another_ffmpeg_in_the_test_image_fails_before_any_run(self) -> None:
        with (
            patch("ci.subprocess.run", side_effect=_Podman(ffmpeg=("7.1.6", "7.1.7"))),
            patch("ci.run_capped") as run,
            pytest.raises(SystemExit),
        ):
            ci._stage_recorder_image_tests()
        run.assert_not_called()

    def test_passes_when_every_test_ran(self) -> None:
        podman = _Podman()

        def run_in_image(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            self._report('<testcase classname="t" name="a"/>')
            return _done(0)

        with (
            patch("ci.subprocess.run", side_effect=podman),
            patch("ci.run_capped", side_effect=run_in_image),
        ):
            ci._stage_recorder_image_tests()
        assert podman.removed

    def test_a_skip_in_the_image_fails_the_stage(self, capsys: pytest.CaptureFixture[str]) -> None:
        """On the host an older FFmpeg may skip a case; in the image that is a failure."""

        def run_in_image(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            skipped = '<skipped message="FFmpeg refuses -max_size 512"/>'
            self._report(f'<testcase classname="t" name="b">{skipped}</testcase>')
            return _done(0)

        with (
            patch("ci.subprocess.run", side_effect=_Podman()),
            patch("ci.run_capped", side_effect=run_in_image),
            pytest.raises(SystemExit),
        ):
            ci._stage_recorder_image_tests()
        assert "t::b: FFmpeg refuses -max_size 512" in capsys.readouterr().out

    def test_a_run_without_a_report_fails_the_stage(self) -> None:
        with (
            patch("ci.subprocess.run", side_effect=_Podman()),
            patch("ci.run_capped", return_value=_done(0)),
            pytest.raises(SystemExit),
        ):
            ci._stage_recorder_image_tests()

    def test_a_stopped_stage_removes_its_container(self) -> None:
        """SIGTERM ends the stage's scope, which holds the client, not the container."""
        podman = _Podman()
        with (
            patch("ci.subprocess.run", side_effect=podman),
            patch("ci.run_capped", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            ci._stage_recorder_image_tests()
        assert podman.removed
