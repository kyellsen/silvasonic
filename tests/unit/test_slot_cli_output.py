"""A result that cannot be printed does not turn a finished slot command into a failure.

The confirming unit carries ``FailureAction=reboot``: an exit code that comes from the output
alone would reboot a station whose slot is already committed.
"""

from __future__ import annotations

import errno
import io
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

_LIBEXEC = Path(__file__).resolve().parents[2] / "deploy" / "slot" / "usr" / "local" / "libexec"
if str(_LIBEXEC) not in sys.path:
    sys.path.insert(0, str(_LIBEXEC))

from silvasonic_slot import cli  # noqa: E402

pytestmark = pytest.mark.unit


class _GoneTerminal(io.StringIO):
    """Standard output whose other end is gone, as a hung-up terminal answers."""

    def write(self, _text: str, /) -> int:
        raise OSError(errno.EIO, "Input/output error")


def _run(command: str, result: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    switcher = mock.Mock()
    getattr(switcher, command.replace("-", "_")).return_value = result
    monkeypatch.setattr(cli, "_build_default_switcher", lambda _args: switcher)
    monkeypatch.setattr(sys, "stdout", _GoneTerminal())
    return cli.main([command, *(["--mode", "normal"] if command == "deadline" else [])])


@pytest.mark.parametrize(
    ("command", "result"),
    [
        ("confirm", {"result": "confirmed", "slot": "b"}),
        ("guard", {"action": "trial_started"}),
        ("first-boot", {"result": "trial_armed"}),
        ("deadline", {"rebooted": False, "reason": "not_a_trial"}),
    ],
)
def test_unit_command_keeps_its_result_without_output(
    command: str, result: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unit's command that succeeded exits 0, and the interpreter's last flush stays quiet."""
    assert _run(command, result, monkeypatch) == cli.EXIT_OK
    print("the interpreter flushes this at its end", flush=True)


@pytest.mark.parametrize("command", ["confirm", "first-boot"])
def test_failed_result_stays_a_failure_without_output(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure action still sees a refused acceptance."""
    assert _run(command, {"result": "failed"}, monkeypatch) == cli.EXIT_ERROR


def test_status_reports_lost_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that exists for its output does not claim success without it."""
    with pytest.raises(OSError, match="Input/output error"):
        _run("status", {"booted_slot": "a"}, monkeypatch)
