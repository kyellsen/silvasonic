"""Unit tests for the recorded Playwright E2E runner in ``tests/e2e/``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.e2e import _browser, test_app_recorded


def _executable(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)
    return tool


@pytest.mark.unit
class TestEnsureWebBuild:
    """``ensure_web_build`` skips an existing build and builds offline when absent."""

    def test_skips_build_when_index_html_exists(self, tmp_path: Path) -> None:
        index = tmp_path / "build" / "index.html"
        index.parent.mkdir(parents=True)
        index.write_text("<html></html>", encoding="utf-8")

        with patch.object(_browser.subprocess, "run") as run:
            _browser.ensure_web_build(tmp_path)

        run.assert_not_called()

    def test_skips_build_when_build_is_newer_than_sources(self, tmp_path: Path) -> None:
        src_file = tmp_path / "src" / "app.html"
        src_file.parent.mkdir(parents=True)
        src_file.write_text("<html></html>", encoding="utf-8")
        os.utime(src_file, (1_000, 1_000))
        os.utime(src_file.parent, (1_000, 1_000))

        # Generated paraglide files written by `pnpm run gate` do not stale the build.
        generated = tmp_path / "src" / "lib" / "paraglide" / "messages.js"
        generated.parent.mkdir(parents=True)
        generated.write_text("export {};\n", encoding="utf-8")
        os.utime(generated, (4_000, 4_000))
        os.utime(tmp_path / "src" / "lib", (1_000, 1_000))
        os.utime(tmp_path / "src", (1_000, 1_000))

        index = tmp_path / "build" / "index.html"
        index.parent.mkdir(parents=True)
        index.write_text("<html></html>", encoding="utf-8")
        os.utime(index, (3_000, 3_000))

        with patch.object(_browser.subprocess, "run") as run:
            _browser.ensure_web_build(tmp_path)

        run.assert_not_called()

    @pytest.mark.parametrize(
        "rel_input",
        ["src/app.html", "messages/en.json", "vite.config.ts"],
    )
    def test_rebuilds_when_input_is_newer_than_build(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        rel_input: str,
    ) -> None:
        tools = tmp_path / "bin"
        pnpm = _executable(tools, "pnpm")
        monkeypatch.setenv("PATH", str(tools))
        monkeypatch.setattr(_browser, "EXTRA_TOOL_DIRS", ())

        web_dir = tmp_path / "web"
        index = web_dir / "build" / "index.html"
        index.parent.mkdir(parents=True)
        index.write_text("<html>old</html>", encoding="utf-8")
        os.utime(index, (1_000, 1_000))

        changed = web_dir / rel_input
        changed.parent.mkdir(parents=True, exist_ok=True)
        changed.write_text("updated", encoding="utf-8")
        os.utime(changed, (2_000, 2_000))

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            assert cmd == [str(pnpm), "run", "build"]
            index.write_text("<html>new</html>", encoding="utf-8")
            os.utime(index, (3_000, 3_000))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with patch.object(_browser.subprocess, "run", side_effect=fake_run) as run:
            _browser.ensure_web_build(web_dir)

        assert run.call_count == 1

    def test_builds_web_when_build_is_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        brew = tmp_path / "brew"
        pnpm = _executable(brew, "pnpm")
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        monkeypatch.setattr(_browser, "EXTRA_TOOL_DIRS", (str(brew),))

        web_dir = tmp_path / "web"
        web_dir.mkdir()

        def fake_run(
            cmd: list[str],
            *,
            cwd: Path,
            env: dict[str, str],
            capture_output: bool,
            text: bool,
            check: bool,
        ) -> subprocess.CompletedProcess[str]:
            assert cmd == [str(pnpm), "run", "build"]
            assert cwd == web_dir
            assert capture_output is True
            assert text is True
            assert check is False
            # Extra tool dir is appended after PATH, never prepended.
            assert env["PATH"].split(os.pathsep) == [str(empty), str(brew)]
            (web_dir / "build").mkdir()
            (web_dir / "build" / "index.html").write_text("<html></html>", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with patch.object(_browser.subprocess, "run", side_effect=fake_run) as run:
            _browser.ensure_web_build(web_dir)

        assert run.call_count == 1
        assert os.environ["PATH"] == str(empty), "process PATH must not be mutated"

    def test_fails_when_pnpm_is_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        monkeypatch.setattr(_browser, "EXTRA_TOOL_DIRS", ())

        with pytest.raises(RuntimeError, match="pnpm not found"):
            _browser.ensure_web_build(tmp_path / "web")

    def test_fails_when_build_command_exits_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tools = tmp_path / "bin"
        _executable(tools, "pnpm")
        monkeypatch.setenv("PATH", str(tools))
        web_dir = tmp_path / "web"
        web_dir.mkdir()
        failed = subprocess.CompletedProcess(["pnpm", "run", "build"], 1, "", "vite build error")

        with (
            patch.object(_browser.subprocess, "run", return_value=failed),
            pytest.raises(RuntimeError, match="vite build error"),
        ):
            _browser.ensure_web_build(web_dir)


@pytest.mark.unit
class TestRunRecordedPlaywright:
    """``run_recorded_playwright`` runs offline in the pinned Playwright image."""

    def test_container_configuration_and_teardown(self, tmp_path: Path) -> None:
        results = tmp_path / "results"
        results.mkdir()
        web_dir = tmp_path / "web"
        web_dir.mkdir()

        wrapped = MagicMock()
        wrapped.wait.return_value = {"StatusCode": 0}
        wrapped.logs.return_value = b"362 passed (40.0s)\n"

        container = MagicMock()
        container.with_kwargs.return_value = container
        container.with_volume_mapping.return_value = container
        container.with_env.return_value = container
        container.with_command.return_value = container
        container.get_wrapped_container.return_value = wrapped

        with patch.object(_browser, "DockerContainer", return_value=container) as docker_cls:
            run = _browser.run_recorded_playwright(results, timeout_s=300, web_dir=web_dir)

        assert _browser.MEMORY_LIMIT == "6g"
        assert run == _browser.BrowserRun(exit_code=0, output="362 passed (40.0s)\n")
        docker_cls.assert_called_once_with(_browser.playwright_image())
        container.with_kwargs.assert_called_once_with(
            log_config={"type": "k8s-file"},
            mem_limit="6g",
            shm_size="1g",
            network_mode="none",
            security_opt=["label=disable"],
            working_dir="/work",
        )
        container.with_network.assert_not_called()
        assert [c.args for c in container.with_volume_mapping.call_args_list] == [
            (str(web_dir), "/work", "rw"),
            (str(results), "/results", "rw"),
        ]
        assert [c.args for c in container.with_env.call_args_list] == [
            ("CI", "1"),
            ("SILVASONIC_E2E_RESULTS", "/results"),
        ]
        container.with_command.assert_called_once_with(
            [
                "node",
                "node_modules/@playwright/test/cli.js",
                "test",
                "--config",
                "playwright.config.ts",
            ]
        )
        wrapped.wait.assert_called_once_with(timeout=300)
        container.start.assert_called_once()
        container.stop.assert_called_once()

    def test_failing_spec_fails_test_and_names_spec_while_keeping_traces(
        self, tmp_path: Path
    ) -> None:
        failing = _browser.BrowserRun(
            exit_code=1,
            output="1) [desktop] > e2e/fleet.spec.ts:344:1 > unknown station id",
        )
        with (
            patch.object(test_app_recorded, "ensure_web_build") as ensure_build,
            patch.object(test_app_recorded, "run_recorded_playwright", return_value=failing),
            pytest.raises(AssertionError, match=r"e2e/fleet\.spec\.ts:344:1"),
        ):
            test_app_recorded.test_recorded_specs_pass(None, tmp_path)

        ensure_build.assert_called_once_with()
        assert tmp_path.exists()

    def test_passing_run_removes_tmp_results_dir(self, tmp_path: Path) -> None:
        passing = _browser.BrowserRun(exit_code=0, output="362 passed")
        with (
            patch.object(test_app_recorded, "ensure_web_build") as ensure_build,
            patch.object(test_app_recorded, "run_recorded_playwright", return_value=passing),
        ):
            test_app_recorded.test_recorded_specs_pass(None, tmp_path)

        ensure_build.assert_called_once_with()
        assert not tmp_path.exists()

    def test_recorded_playwright_config_covers_both_projects_and_results_env(self) -> None:
        config = (_browser.WEB / "playwright.config.ts").read_text(encoding="utf-8")
        assert "SILVASONIC_E2E_RESULTS" in config
        assert 'name: "desktop"' in config
        assert 'name: "phone"' in config


@pytest.mark.unit
class TestRunPlaywright:
    """``run_playwright`` supports container networks and host-network native stacks."""

    def test_joins_container_network_with_6g_memory_limit(self, tmp_path: Path) -> None:
        results = tmp_path / "results"
        results.mkdir()
        network = MagicMock()

        wrapped = MagicMock()
        wrapped.wait.return_value = {"StatusCode": 0}
        wrapped.logs.return_value = b"passed\n"

        container = MagicMock()
        container.with_kwargs.return_value = container
        container.with_volume_mapping.return_value = container
        container.with_env.return_value = container
        container.with_network.return_value = container
        container.with_command.return_value = container
        container.get_wrapped_container.return_value = wrapped

        with patch.object(_browser, "DockerContainer", return_value=container):
            run = _browser.run_playwright(
                network,
                "http://test-gateway",
                ("user", "pass"),
                {"recording": "r1"},
                results,
                timeout_s=120,
                extra_hosts={"test-gateway": "10.89.0.2"},
            )

        assert run == _browser.BrowserRun(exit_code=0, output="passed\n")
        container.with_network.assert_called_once_with(network)
        container.with_kwargs.assert_called_once_with(
            log_config={"type": "k8s-file"},
            mem_limit="6g",
            shm_size="1g",
            security_opt=["label=disable"],
            working_dir="/work",
            extra_hosts={"test-gateway": "10.89.0.2"},
        )
        container.start.assert_called_once()
        container.stop.assert_called_once()

    def test_host_network_mode_skips_with_network(self, tmp_path: Path) -> None:
        results = tmp_path / "results"
        results.mkdir()

        wrapped = MagicMock()
        wrapped.wait.return_value = {"StatusCode": 0}
        wrapped.logs.return_value = b"native passed\n"

        container = MagicMock()
        container.with_kwargs.return_value = container
        container.with_volume_mapping.return_value = container
        container.with_env.return_value = container
        container.with_network.return_value = container
        container.with_command.return_value = container
        container.get_wrapped_container.return_value = wrapped

        with patch.object(_browser, "DockerContainer", return_value=container):
            run = _browser.run_playwright(
                None,
                "http://127.0.0.1:18443",
                ("user", "pass"),
                {"recording": "r1"},
                results,
                timeout_s=120,
                network_mode="host",
            )

        assert run == _browser.BrowserRun(exit_code=0, output="native passed\n")
        container.with_network.assert_not_called()
        container.with_kwargs.assert_called_once_with(
            log_config={"type": "k8s-file"},
            mem_limit="6g",
            shm_size="1g",
            network_mode="host",
            security_opt=["label=disable"],
            working_dir="/work",
        )
        container.start.assert_called_once()
        container.stop.assert_called_once()

    def test_rejects_missing_or_ambiguous_network_configuration(self, tmp_path: Path) -> None:
        results = tmp_path / "results"
        results.mkdir()

        with pytest.raises(ValueError, match="network"):
            _browser.run_playwright(
                None,
                "http://127.0.0.1:18443",
                ("user", "pass"),
                {},
                results,
                timeout_s=10,
            )

        with pytest.raises(ValueError, match="network"):
            _browser.run_playwright(
                MagicMock(),
                "http://127.0.0.1:18443",
                ("user", "pass"),
                {},
                results,
                timeout_s=10,
                network_mode="host",
            )
