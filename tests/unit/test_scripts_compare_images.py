"""Unit tests for scripts/compare_images.py: what two images hold, and what differs.

The script proves that a Containerfile change leaves the image a station runs
as it was. These tests run its lister
on a directory of their own, and hold its parsing and its verdict without
Podman.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import compare_images
import pytest


def _line(kind: str, name: str, value: str) -> str:
    return json.dumps([kind, name, value])


_LISTING = [
    _line("dpkg", "libsndfile1", "1.2.2-2"),
    _line("venv", "silvasonic-processor", "0.9.0"),
    _line("file", "/usr/lib/libsndfile.so.1", "-rwxr-xr-x 0:0 1111"),
    _line("file", "/app/a file.txt", "-rw-r--r-- 0:0 2222"),
    _line("link", "/usr/bin/python3", "lrwxrwxrwx 0:0 -> python3.14"),
    "Some noise the shell printed",
]


def _list(root: Path) -> dict[tuple[str, str], str]:
    """Run the lister on ``root`` with this interpreter, as the image's python3 would."""
    result = subprocess.run(
        [sys.executable, "-I", "-", str(root)],
        input=compare_images.LISTER,
        capture_output=True,
        text=True,
        check=True,
    )
    entries = compare_images.parse(result.stdout.splitlines())
    return {key: value for key, value in entries.items() if key[0] not in ("dpkg", "venv")}


@pytest.mark.unit
class TestLister:
    """What the lister records of a tree."""

    def test_records_type_mode_owner_and_content(self, tmp_path: Path) -> None:
        tool = tmp_path / "bin tool"
        tool.write_bytes(b"x")
        tool.chmod(0o4755)
        (tmp_path / "empty").mkdir()
        (tmp_path / "to it").symlink_to("bin tool")
        found = _list(tmp_path)
        owner = f"{os.getuid()}:{os.getgid()}"
        assert found[("file", str(tool))].startswith(f"-rwsr-xr-x {owner} ")
        assert found[("dir", str(tmp_path / "empty"))].startswith("drwx")
        assert found[("link", str(tmp_path / "to it"))].endswith(" -> bin tool")

    def test_a_mode_change_alone_is_a_difference(self, tmp_path: Path) -> None:
        tool = tmp_path / "tool"
        tool.write_bytes(b"x")
        before = _list(tmp_path)
        tool.chmod(0o4755)
        assert before[("file", str(tool))] != _list(tmp_path)[("file", str(tool))]

    def test_leaves_out_uv_build_timestamps(self, tmp_path: Path) -> None:
        info = tmp_path / "pkg-1.0.dist-info"
        info.mkdir()
        record = "pkg/__init__.py,sha256=a,1\npkg-1.0.dist-info/uv_cache.json,sha256={},2\n"
        (info / "uv_cache.json").write_text('{"timestamp": 1}')
        (info / "RECORD").write_text(record.format("b"))
        before = _list(tmp_path)
        (info / "uv_cache.json").write_text('{"timestamp": 2}')
        (info / "RECORD").write_text(record.format("c"))
        assert ("file", str(info / "uv_cache.json")) not in before
        assert before == _list(tmp_path)


@pytest.mark.unit
class TestParse:
    def test_keys_each_entry_by_kind_and_name(self) -> None:
        entries = compare_images.parse(_LISTING)
        assert entries[("dpkg", "libsndfile1")] == "1.2.2-2"
        assert entries[("file", "/app/a file.txt")] == "-rw-r--r-- 0:0 2222"
        assert entries[("link", "/usr/bin/python3")] == "lrwxrwxrwx 0:0 -> python3.14"

    def test_ignores_lines_that_are_no_entry(self) -> None:
        assert len(compare_images.parse(_LISTING)) == 5

    def test_the_configuration_without_the_build_label(self) -> None:
        config = {
            "Cmd": ["silvasonic.processor"],
            "Labels": {"org.silvasonic.build": "x", "a": "b"},
        }
        entries = compare_images.config_entries(config)
        assert entries[("config", "Labels")] == '{"a": "b"}'
        assert entries[("config", "Cmd")] == '["silvasonic.processor"]'

    def test_an_empty_listing_is_refused(self) -> None:
        """Two empty listings would compare as identical (stdin not attached, 2026-12-06)."""
        empty = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("compare_images.subprocess.run", return_value=empty), pytest.raises(SystemExit):
            compare_images.contents("image")

    def test_runs_the_lister_on_stdin_and_never_pulls(self) -> None:
        full = subprocess.CompletedProcess(args=[], returncode=0, stdout="\n".join(_LISTING))
        with (
            patch("compare_images.subprocess.run", return_value=full) as run,
            patch("compare_images.configuration", return_value={}),
        ):
            compare_images.contents("image")
        argv = run.call_args.args[0]
        assert "-i" in argv
        assert "--pull=never" in argv
        assert run.call_args.kwargs["input"] == compare_images.LISTER


@pytest.mark.unit
class TestVerdict:
    def _run(self, before: list[str], after: list[str], *allow: str) -> int:
        listings = {"a": compare_images.parse(before), "b": compare_images.parse(after)}
        with patch("compare_images.contents", side_effect=listings.__getitem__):
            return compare_images.main(["a", "b", *[f"--allow={path}" for path in allow]])

    def test_identical_images_pass(self) -> None:
        assert self._run(_LISTING, _LISTING) == 0

    def test_an_allowed_source_file_may_differ(self) -> None:
        changed = _line("file", "/app/a file.txt", "-rw-r--r-- 0:0 3333")
        after = [*_LISTING[:3], changed, *_LISTING[4:]]
        assert self._run(_LISTING, after, "/app/a file.txt") == 0

    def test_another_file_fails(self, capsys: pytest.CaptureFixture[str]) -> None:
        changed = _line("file", "/usr/lib/libsndfile.so.1", "-rwxr-xr-x 0:0 9999")
        after = [changed if "1111" in line else line for line in _LISTING]
        assert self._run(_LISTING, after, "/app/a file.txt") == 1
        assert "DIFFERS: file /usr/lib/libsndfile.so.1" in capsys.readouterr().out

    def test_a_changed_configuration_fails(self) -> None:
        before = [*_LISTING, _line("config", "Cmd", '["silvasonic.processor"]')]
        after = [*_LISTING, _line("config", "Cmd", '["pytest"]')]
        assert self._run(before, after, "Cmd") == 1

    def test_an_added_package_fails_even_where_a_path_is_allowed(self) -> None:
        after = [*_LISTING, _line("venv", "pytest", "9.0.0")]
        assert self._run(_LISTING, after, "pytest") == 1
