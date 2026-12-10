"""Unit tests for ``scripts/ci.py::_validate_caddyfile`` failure reporting (R3)."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import ci
import pytest


def _failed(
    returncode: int,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["podman", "run"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


@pytest.mark.unit
class TestValidateCaddyfileFailureOutput:
    """A failed ``caddy validate`` prints its exit code and complete output (tail 40)."""

    def test_caddy_error_prints_exit_code_and_both_streams(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = (
            '{"level":"info","msg":"using config from file"}\n'
            '{"level":"warn","msg":"caddyfile adapter notice"}\n'
        )
        stderr = (
            '{"level":"info","msg":"adapting caddyfile"}\n'
            '{"level":"error","msg":"unrecognized directive foo"}\n'
        )
        with patch("ci.subprocess.run", return_value=_failed(1, stdout=stdout, stderr=stderr)):
            ok = ci._validate_caddyfile("services/gateway/Caddyfile", {})

        assert ok is False
        out = capsys.readouterr().out
        header = out.splitlines()[0]
        assert "1" in header
        assert "using config from file" in out
        assert "caddyfile adapter notice" in out
        assert "adapting caddyfile" in out
        assert "unrecognized directive foo" in out

    def test_podman_error_without_error_field_prints_exit_code_and_all_lines(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = "Trying to run container\n"
        stderr = (
            "Error: no stage or image found with that name\n"
            "container storage lookup failed\n"
            "check local image store\n"
            "aborted before entrypoint\n"
        )
        with patch("ci.subprocess.run", return_value=_failed(125, stdout=stdout, stderr=stderr)):
            ok = ci._validate_caddyfile("services/gateway/Caddyfile", {})

        assert ok is False
        out = capsys.readouterr().out
        header = out.splitlines()[0]
        assert "125" in header
        assert "Trying to run container" in out
        assert "Error: no stage or image found with that name" in out
        assert "container storage lookup failed" in out
        assert "check local image store" in out
        assert "aborted before entrypoint" in out

    @pytest.mark.parametrize(
        ("stdout", "stderr"),
        [("", ""), ("   \n\t\n", "")],
        ids=["empty", "whitespace-only"],
    )
    def test_empty_output_prints_no_output_with_exit_code(
        self,
        capsys: pytest.CaptureFixture[str],
        stdout: str,
        stderr: str,
    ) -> None:
        with patch("ci.subprocess.run", return_value=_failed(125, stdout=stdout, stderr=stderr)):
            ok = ci._validate_caddyfile("services/gateway/Caddyfile", {})

        assert ok is False
        out = capsys.readouterr().out
        header = out.splitlines()[0]
        assert "125" in header
        assert "no output" in out.lower()

    def test_long_output_is_capped_to_the_last_40_lines(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stdout = "\n".join(f"stdout-line-{i:02d}" for i in range(1, 31)) + "\n"
        stderr = "\n".join(f"stderr-line-{i:02d}" for i in range(31, 61)) + "\n"
        with patch("ci.subprocess.run", return_value=_failed(2, stdout=stdout, stderr=stderr)):
            ok = ci._validate_caddyfile("services/gateway/Caddyfile", {})

        assert ok is False
        out = capsys.readouterr().out
        header = out.splitlines()[0]
        assert "2" in header
        # 60 lines total -> lines 1..20 dropped, lines 21..60 kept.
        assert "stdout-line-20" not in out
        assert "stdout-line-21" in out
        assert "stdout-line-30" in out
        assert "stderr-line-31" in out
        assert "stderr-line-60" in out
        body_lines = [line for line in out.splitlines() if "line-" in line]
        assert len(body_lines) == 40
