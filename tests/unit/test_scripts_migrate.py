"""Unit tests for scripts/migrate.py, the first half of `just update` (ADR-0039)."""

from __future__ import annotations

from unittest.mock import patch

import migrate
import pytest
from compose import compose


@pytest.mark.unit
class TestMigrateWhileTheStackRuns:
    """The step runs on its own and hands its exit code to whoever called it."""

    @pytest.mark.parametrize("code", [0, 1, 3, 4, 5, 6])
    def test_exit_code_is_the_steps(self, code: int) -> None:
        """`just update` restarts only on 0; the playbook reads the reason from the code."""
        with (
            patch("migrate.ensure_initialized"),
            patch("migrate.compose", return_value=code) as run,
        ):
            assert migrate.main() == code

        run.assert_called_once_with("run", "--rm", "--no-deps", "database-migrate", check=False)

    def test_compose_returns_the_exit_code_of_run(self) -> None:
        """podman-compose run exits with the container's code; compose() passes it on."""
        with (
            patch("compose.shutil.which", return_value="/usr/bin/podman-compose"),
            patch("compose.load_env_value", return_value=None),
            patch("compose.subprocess.run") as run,
        ):
            run.return_value.returncode = 6
            assert compose("run", "--rm", "--no-deps", "database-migrate", check=False) == 6
