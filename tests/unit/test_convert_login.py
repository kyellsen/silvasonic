"""Unit tests for step 2 where the operator signs in as the station user (ADR-0044 A-31)."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

CONVERT_DIR = Path(__file__).resolve().parents[2] / "deploy" / "convert"
DEFAULT_KEYS = ".ssh/authorized_keys .ssh/authorized_keys2"


def _module(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _station(tmp_path: Path, *, sshd_reads_dropin: bool = True) -> tuple[Path, str, str]:
    root = tmp_path / "root"
    keys = root / "home/op/.ssh/authorized_keys"
    keys.parent.mkdir(parents=True)
    keys.write_text("ssh-ed25519 AAAA op\n", encoding="utf-8")
    keys.chmod(0o600)
    (root / "etc/ssh/sshd_config.d").mkdir(parents=True)
    dropin = root / "etc/ssh/sshd_config.d/00-silvasonic-convert.conf"
    lines = f'v="AuthorizedKeysFile {DEFAULT_KEYS}"\n'
    if sshd_reads_dropin:
        lines += f'[ -f {dropin} ] && v="$(grep ^Auth {dropin})"\n'
    sshd = _script(
        tmp_path / "sshd",
        lines + 'echo "port 22"; echo "$v" | sed s/^A[a-zA-Z]*/authorizedkeysfile/',
    )
    systemctl = _script(tmp_path / "systemctl", f'echo "$@" >> {tmp_path}/calls')
    return root, sshd, systemctl


class TestSignInStaysOpen:
    """Between two owners of ``~/.ssh`` sshd must still find a key it may use."""

    def test_a_copy_of_the_keys_that_root_owns_is_read_and_taken_back(self, tmp_path: Path) -> None:
        login = _module("_convert.login")
        root, sshd, systemctl = _station(tmp_path)

        for _ in range(2):  # a step that is run again finds its own files
            assert login.keep_open(
                root=root, user="op", home="/home/op", systemctl_bin=systemctl, sshd_bin=sshd
            )
        copy = root / "etc/ssh/silvasonic-convert-keys/op"
        assert copy.read_text(encoding="utf-8") == "ssh-ed25519 AAAA op\n"
        assert copy.stat().st_mode & 0o777 == 0o644
        assert copy.parent.stat().st_mode & 0o777 == 0o755
        dropin = root / "etc/ssh/sshd_config.d/00-silvasonic-convert.conf"
        assert f"{DEFAULT_KEYS} /etc/ssh/silvasonic-convert-keys/%u" in dropin.read_text("utf-8")
        assert "try-reload-or-restart ssh.service" in (tmp_path / "calls").read_text("utf-8")

        login.close(root=root, systemctl_bin=systemctl)
        assert not dropin.exists()
        assert not copy.parent.exists()

    def test_an_sshd_that_ignores_the_setting_stops_the_step(self, tmp_path: Path) -> None:
        login = _module("_convert.login")
        common = _module("_convert.common")
        root, sshd, systemctl = _station(tmp_path, sshd_reads_dropin=False)
        with pytest.raises(common.PreconditionError, match="nothing was changed"):
            login.keep_open(
                root=root, user="op", home="/home/op", systemctl_bin=systemctl, sshd_bin=sshd
            )

    def test_an_account_without_keys_needs_nothing(self, tmp_path: Path) -> None:
        login = _module("_convert.login")
        root, sshd, systemctl = _station(tmp_path)
        assert not login.keep_open(
            root=root, user="x", home="/var/lib/x", systemctl_bin=systemctl, sshd_bin=sshd
        )
        assert not (root / "etc/ssh/silvasonic-convert-keys").exists()


class TestSessions:
    """Every process of a session has the old number."""

    def test_a_session_is_known_by_its_control_group(self, tmp_path: Path) -> None:
        login = _module("_convert.login")
        for pid, group in {
            "1": "0::/init.scope",
            "20": "0::/system.slice/silvasonic-api.service",
            "30": "0::/user.slice/user-1000.slice/session-4.scope",
        }.items():
            (tmp_path / pid).mkdir()
            (tmp_path / pid / "cgroup").write_text(group + "\n", encoding="utf-8")
        assert login.has_session(1000, proc_root=tmp_path)
        assert not login.has_session(100, proc_root=tmp_path)
        assert not login.has_session(450, proc_root=tmp_path)

    def test_sessions_that_come_back_are_ended_until_none_is_left(self, tmp_path: Path) -> None:
        step2 = _module("_convert.step2")
        common = _module("_convert.common")
        systemctl = _script(tmp_path / "systemctl", f'echo "$@" >> {tmp_path}/calls')
        # Signed in, signed in again right after the cut, then nobody.
        answers = iter([["a"], ["b"], ["b"], []])
        step2._end_processes(
            1000, systemctl_bin=systemctl, pause_s=0, probe=lambda _uid: next(answers)
        )
        calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
        assert calls == ["stop user-1000.slice user@1000.service"] * 2
        with pytest.raises(common.PreconditionError, match=r"UID 1000: pid=7\(x\)"):
            step2._end_processes(
                1000, systemctl_bin=systemctl, attempts=2, pause_s=0, probe=lambda _u: ["pid=7(x)"]
            )


class TestStep2Detaches:
    """The command must not run inside the session it is about to end."""

    @pytest.mark.parametrize("command", ["step2", "step2-rollback"])
    def test_apply_starts_itself_again_outside_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
    ) -> None:
        convert = _module("convert")
        step2 = _module("_convert.step2")
        login = _module("_convert.login")
        ran: list[bool] = []
        started: list[list[str]] = []
        name = "run_step2" if command == "step2" else "run_step2_rollback"
        monkeypatch.setattr(step2, name, lambda **kw: ran.append(kw["apply"]) or {})
        monkeypatch.setattr(login, "has_session", lambda uid: uid in (1000, 450))
        monkeypatch.setattr(login, "run_detached", lambda argv: started.append(list(argv)))
        (tmp_path / "state.json").write_text(
            json.dumps({"schema_version": 1, "station_user": {"uid": 1000}}), encoding="utf-8"
        )
        argv = ["--allow-non-root", "--state-dir", str(tmp_path), "--disk", "/dev/x", "--apply"]
        monkeypatch.setattr(sys, "argv", ["convert.py", *argv, command])

        assert convert.main([*argv, command]) == 0
        assert ran == [False]  # what is refused beforehand is refused in front of the operator
        assert started[0][-2:] == [command, "--detached"]

        assert convert.main([*argv, command, "--detached"]) == 0
        assert ran == [False, True]
        assert len(started) == 1

    def test_the_unit_is_started_by_the_service_manager(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        login = _module("_convert.login")
        common = _module("_convert.common")
        run = _script(tmp_path / "systemd-run", f'echo "$@" > {tmp_path}/argv')
        login.run_detached(["python3", "convert.py"], systemd_run_bin=run)
        argv = (tmp_path / "argv").read_text(encoding="utf-8")
        assert "--unit=silvasonic-convert-step2-run" in argv
        assert argv.rstrip().endswith("python3 convert.py")
        assert "journalctl -u silvasonic-convert-step2-run" in capsys.readouterr().out
        failing = _script(tmp_path / "failing", "echo no bus >&2; exit 1")
        with pytest.raises(common.PreconditionError, match="no bus"):
            login.run_detached(["x"], systemd_run_bin=failing)


def test_detached_command_line_is_accepted_by_the_real_program(tmp_path: Path) -> None:
    """The arguments the unit is started with parse, and the refusal is the program's own."""
    res = subprocess.run(
        [
            sys.executable, "-I", "-B", str(CONVERT_DIR / "convert.py"),
            "--allow-non-root", "--root", str(tmp_path), "--state-dir", str(tmp_path / "s"),
            "--disk", "/dev/null", "--apply", "step2", "--detached",
        ],
        capture_output=True, text=True, check=False, env={**os.environ},
    )  # fmt: skip
    assert res.returncode != 2, res.stderr
    assert "ERROR" in res.stderr
