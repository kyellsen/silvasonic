"""Unit tests for scripts/compare_images.py: what two images hold, and what differs.

The script proves that a Containerfile change leaves the image a station runs
as it was (the Recorder's test stage, 2026-12-06); these tests hold its
parsing and its verdict without Podman.
"""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import compare_images
import pytest

_LISTING = [
    "dpkg ffmpeg 7:7.1.2-1",
    "venv silvasonic-recorder 0.9.0",
    "file /usr/bin/ffmpeg 1111",
    "file /app/a file with spaces.txt 2222",
    "link /usr/bin/python3 python3.14",
    "Some noise the shell printed",
]


@pytest.mark.unit
class TestParse:
    def test_keys_each_entry_by_kind_and_name(self) -> None:
        entries = compare_images.parse(_LISTING)
        assert entries[("dpkg", "ffmpeg")] == "7:7.1.2-1"
        assert entries[("venv", "silvasonic-recorder")] == "0.9.0"
        assert entries[("link", "/usr/bin/python3")] == "python3.14"

    def test_a_path_with_spaces_keeps_them(self) -> None:
        assert compare_images.parse(_LISTING)[("file", "/app/a file with spaces.txt")] == "2222"

    def test_ignores_lines_of_no_kind(self) -> None:
        assert len(compare_images.parse(_LISTING)) == 5

    def test_an_empty_listing_is_refused(self) -> None:
        """Two empty listings would compare as identical (stdin not attached, 2026-12-06)."""
        empty = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("compare_images.subprocess.run", return_value=empty), pytest.raises(SystemExit):
            compare_images.contents("image")

    def test_the_listing_reaches_the_shell_on_stdin(self) -> None:
        full = subprocess.CompletedProcess(args=[], returncode=0, stdout="\n".join(_LISTING))
        with patch("compare_images.subprocess.run", return_value=full) as run:
            compare_images.contents("image")
        assert "-i" in run.call_args.args[0]
        assert run.call_args.kwargs["input"] == compare_images.LIST_SCRIPT


@pytest.mark.unit
class TestVerdict:
    def _run(self, before: list[str], after: list[str], *allow: str) -> int:
        listings = {"a": compare_images.parse(before), "b": compare_images.parse(after)}
        with patch("compare_images.contents", side_effect=listings.__getitem__):
            return compare_images.main(["a", "b", *[f"--allow={path}" for path in allow]])

    def test_identical_images_pass(self) -> None:
        assert self._run(_LISTING, _LISTING) == 0

    def test_an_allowed_source_file_may_differ(self) -> None:
        after = [*_LISTING[:3], "file /app/a file with spaces.txt 3333", *_LISTING[4:]]
        assert self._run(_LISTING, after, "/app/a file with spaces.txt") == 0

    def test_another_file_fails(self, capsys: pytest.CaptureFixture[str]) -> None:
        after = [
            "file /usr/bin/ffmpeg 9999" if "ffmpeg 1111" in line else line for line in _LISTING
        ]
        assert self._run(_LISTING, after, "/app/a file with spaces.txt") == 1
        assert "DIFFERS: file /usr/bin/ffmpeg: 1111 -> 9999" in capsys.readouterr().out

    def test_an_added_package_fails_even_where_a_path_is_allowed(self) -> None:
        after = [*_LISTING, "venv pytest 9.0.0"]
        assert self._run(_LISTING, after, "pytest") == 1
