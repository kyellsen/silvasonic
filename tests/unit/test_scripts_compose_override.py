"""Unit tests for scripts/compose.py: Development Mode and compose.override.yml."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from compose import OVERRIDE_FILE, compose


def _command(root: Path, dev_mode: str) -> list[str]:
    """Return the podman-compose command compose() builds in ``root``."""
    with (
        patch("compose.PROJECT_ROOT", root),
        patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
        patch("compose.load_env_value", return_value=None),
        patch.dict("os.environ", {"SILVASONIC_DEVELOPMENT_MODE": dev_mode}),
        patch("compose.run_command") as run,
    ):
        compose("build")
    return run.call_args.args[0]


def _files(cmd: list[str]) -> list[str]:
    """Return the compose files the command names, in order."""
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-f"]


@pytest.mark.unit
class TestOverrideFile:
    """The override joins only where the checkout has one."""

    def test_development_mode_loads_an_existing_override(self, tmp_path: Path) -> None:
        """Hot-reloading stays as it was in a checkout with the file."""
        (tmp_path / OVERRIDE_FILE).write_text("services: {}\n")

        assert _files(_command(tmp_path, "true")) == ["compose.yml", OVERRIDE_FILE]

    def test_development_mode_without_override_uses_compose_alone(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A fresh clone or worktree has no override; naming it would fail the run."""
        assert _files(_command(tmp_path, "true")) == ["compose.yml"]
        assert OVERRIDE_FILE in capsys.readouterr().out

    def test_production_mode_ignores_an_existing_override(self, tmp_path: Path) -> None:
        """Without Development Mode the override never joins."""
        (tmp_path / OVERRIDE_FILE).write_text("services: {}\n")

        assert _files(_command(tmp_path, "false")) == ["compose.yml"]
