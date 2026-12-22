"""Shared guest-side station bootstrap and installer command builders (L8).

Used by both ``StationBox`` (rootless Podman) and ``StationVm`` (QEMU) so
station root setup, operator script extraction, ``init-env``, ``install.py``,
and ``accept_station.py`` stay in one place without drift.
"""

from __future__ import annotations

from collections.abc import Sequence

#: Root-only directory inside a station guest holding staged release tarballs and scripts.
STAGED_RELEASE_DIR: str = "/root/silvasonic-release"


def build_prepare_station_root_script(*, add_audio_group: bool = False) -> str:
    """Return the shell script creating minimal station prerequisites before P3/P4 land."""
    audio_line = "usermod -aG audio silvasonic\n" if add_audio_group else ""
    dirs = "/var/lib/silvasonic /var/lib/silvasonic/recorder"
    if add_audio_group:
        dirs += " /var/lib/silvasonic/config/recorder"
    return (
        "id silvasonic >/dev/null 2>&1 || "
        "useradd --system --home-dir /var/lib/silvasonic --no-create-home "
        "--shell /usr/sbin/nologin silvasonic\n"
        f"{audio_line}"
        f"install -d -m 0755 -o silvasonic -g silvasonic {dirs}\n"
        "install -d -m 0755 /etc/silvasonic\n"
        f"install -d -m 0700 {STAGED_RELEASE_DIR}\n"
    )


def build_gateway_env_content(password_hash: str, *, user: str = "admin") -> str:
    """Render ``/etc/silvasonic/gateway.env`` from a hashed Caddy password."""
    return f"SILVASONIC_GATEWAY_USER={user}\nSILVASONIC_GATEWAY_PASSWORD_HASH={password_hash}\n"


def build_extract_operator_scripts_py(tarball_dest: str) -> str:
    """Return the inline Python snippet extracting operator scripts from a staged tarball."""
    return (
        "import os, shutil, subprocess, tarfile, tempfile\n"
        "from pathlib import Path\n"
        f"tb = Path({tarball_dest!r})\n"
        f"out = Path({STAGED_RELEASE_DIR!r})\n"
        "with tempfile.TemporaryDirectory() as td:\n"
        "    raw = Path(td) / 'r.tar'\n"
        "    zcmd = ['zstd', '-q', '-d', '-f', '-o', str(raw), str(tb)]\n"
        "    subprocess.run(zcmd, check=True)\n"
        "    with tarfile.open(raw, 'r:') as tf:\n"
        "        for name in ('install.py', 'migrate_station.py', 'recorder_check.py'):\n"
        "            fh = tf.extractfile(f'deploy/native/{name}')\n"
        "            if fh is not None:\n"
        "                dst = out / name\n"
        "                with fh, dst.open('wb') as wf:\n"
        "                    shutil.copyfileobj(fh, wf)\n"
        "                if os.geteuid() == 0:\n"
        "                    os.chown(dst, 0, 0)\n"
        "                os.chmod(dst, 0o644)\n"
    )


def build_init_env_args(
    *,
    data_root: str = "/var/lib/silvasonic",
    runtime_path: str = "/run/silvasonic",
) -> list[str]:
    """Return ``install.py`` arguments for ``init-env``."""
    return ["init-env", "--data-root", data_root, "--runtime-path", runtime_path]


def build_installer_argv(args: Sequence[str]) -> list[str]:
    """Return the guest argv invoking staged ``install.py``."""
    return ["python3", "-I", f"{STAGED_RELEASE_DIR}/install.py", *args]


def build_accept_station_argv(*, skip_recorder: bool = True, window_s: int = 5) -> list[str]:
    """Return the guest argv invoking ``accept_station.py`` from ``/opt/silvasonic/current``."""
    argv = [
        "python3",
        "-I",
        "/opt/silvasonic/current/deploy/native/accept_station.py",
        "--window",
        str(window_s),
    ]
    if skip_recorder:
        argv.append("--skip-recorder")
    return argv
