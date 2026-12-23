"""The operator's sign-in while step 2 changes the number of the account they sign in with.

On a station whose login account is also the station user, every session holds processes of the
old number, so the step has to end them and run without them. And between the first and the last
changed owner a power cut may leave ``~/.ssh`` with a number that is no longer the account's:
sshd then refuses the key, and nobody can sign in to finish the step. A copy of the keys that
belongs to root and that everybody may read keeps the door open at every moment.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from _convert.common import (
    REBOOT_NOTICE_S,
    PreconditionError,
    atomic_write_bytes,
    under_root,
)

DETACHED_UNIT = "silvasonic-convert-step2-run"
KEYS_DIR = "/etc/ssh/silvasonic-convert-keys"
SSHD_DROPIN = "/etc/ssh/sshd_config.d/00-silvasonic-convert.conf"


def has_session(uid: int, *, proc_root: Path = Path("/proc")) -> bool:
    """Whether a process belongs to a session, or to the user manager, of *uid*."""
    marker = f"/user-{uid}.slice/"
    for entry in proc_root.glob("[0-9]*/cgroup"):
        try:
            if marker in entry.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def run_detached(argv: Sequence[str], *, systemd_run_bin: str = "systemd-run") -> None:
    """Start *argv* as a unit of its own, so that it outlives the operator's session."""
    proc = subprocess.run(
        [
            systemd_run_bin,
            f"--unit={DETACHED_UNIT}",
            "--collect",
            "--same-dir",
            "--description=Silvasonic conversion, step 2, detached from the operator's session",
            *argv,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PreconditionError(
            f"could not start step 2 detached from this session: {proc.stderr.strip()!r}"
        )
    print(
        f"Step 2 now runs on its own as {DETACHED_UNIT}.service. It ends this session in about "
        f"{REBOOT_NOTICE_S} seconds, because the session belongs to the account whose number "
        "changes.\nSign in again and follow it:\n"
        f"  sudo journalctl -u {DETACHED_UNIT} -f\n"
        "It is done when `status` names step 2 as proven."
    )


def end_sessions(
    uid: int,
    *,
    systemctl_bin: str,
    notice_s: float = REBOOT_NOTICE_S,
    session_probe: Callable[[int], bool] = has_session,
    attempts: int = 3,
) -> None:
    """End every session of *uid* and its user manager, after a notice."""
    if not session_probe(uid):
        return
    time.sleep(notice_s)
    for _ in range(attempts):
        subprocess.run(
            [systemctl_bin, "stop", f"user-{uid}.slice", f"user@{uid}.service"],
            capture_output=True,
            text=True,
            check=False,
        )
        if not session_probe(uid):
            return
        time.sleep(1.0)
    raise PreconditionError(f"sessions of UID {uid} did not end; nothing was changed")


def _keys_files(sshd_bin: str) -> list[str]:
    proc = subprocess.run([sshd_bin, "-T"], capture_output=True, text=True, check=False)
    for line in proc.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "authorizedkeysfile" and value.strip():
            return value.split()
    raise PreconditionError(
        f"cannot read the effective sshd configuration: {proc.stderr.strip()!r}"
    )


def _reload(systemctl_bin: str) -> None:
    subprocess.run(
        [systemctl_bin, "try-reload-or-restart", "ssh.service"],
        capture_output=True,
        text=True,
        check=False,
    )


def keep_open(
    *, root: Path, user: str, home: str, systemctl_bin: str, sshd_bin: str = "/usr/sbin/sshd"
) -> bool:
    """Let sshd accept *user*'s keys from a copy that no change of owner can close.

    Refuses when sshd does not take the setting: then nothing was changed yet. Returns ``False``
    for an account without keys, which nobody signs in with.
    """
    source = under_root(root, f"{home}/.ssh/authorized_keys")
    if not source.is_file():
        return False
    copy = f"{KEYS_DIR}/%u"
    keys_dir = under_root(root, KEYS_DIR)
    keys_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(keys_dir, 0o755)
    atomic_write_bytes(keys_dir / user, source.read_bytes(), mode=0o644)
    files = _keys_files(sshd_bin)
    if copy not in files:
        atomic_write_bytes(
            under_root(root, SSHD_DROPIN),
            (
                "# Written by the conversion's step 2, which removes it when it is done.\n"
                f"AuthorizedKeysFile {' '.join([*files, copy])}\n"
            ).encode(),
            mode=0o644,
        )
        if copy not in _keys_files(sshd_bin):
            under_root(root, SSHD_DROPIN).unlink(missing_ok=True)
            raise PreconditionError(
                f"sshd does not read {SSHD_DROPIN}: signing in could become impossible "
                "in the middle of the step; nothing was changed"
            )
    _reload(systemctl_bin)
    return True


def close(*, root: Path, systemctl_bin: str) -> None:
    """Take back what :func:`keep_open` set up."""
    under_root(root, SSHD_DROPIN).unlink(missing_ok=True)
    shutil.rmtree(under_root(root, KEYS_DIR), ignore_errors=True)
    _reload(systemctl_bin)
