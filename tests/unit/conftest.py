"""Configuration for root-level unit tests.

Adds ``scripts/`` to ``sys.path`` so that ``common`` and ``setup`` modules
can be imported directly in tests without relative path gymnastics.

This runs before any test module import via the pytest conftest mechanism.
"""

import builtins
import io
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

# Make scripts/ importable as top-level modules (common, setup, …)
_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _probe_ansible_playbook_header(config: pytest.Config) -> str:
    """Return a single-line summary of the ``ansible-playbook`` engine on ``PATH``."""
    binary = shutil.which("ansible-playbook")
    if binary is None:
        return "ansible-playbook: not on PATH"

    tmp_factory = getattr(config, "_tmp_path_factory", None)
    if tmp_factory is None:
        return f"ansible-playbook: {binary} (no tmp_path_factory for version probe)"

    work = Path(tmp_factory.mktemp("ansible-ver"))
    home = work / "h"
    local_tmp = work / "l"
    remote_tmp = work / "r"
    for directory in (home, local_tmp, remote_tmp):
        directory.mkdir(parents=True, exist_ok=True)
    cfg = work / "ansible.cfg"
    cfg.write_text("[defaults]\n", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "LC_ALL": os.environ.get("LC_ALL") or os.environ.get("LANG") or "C.UTF-8",
        "ANSIBLE_CONFIG": str(cfg),
        "ANSIBLE_HOME": str(home),
        "ANSIBLE_LOCAL_TEMP": str(local_tmp),
        "ANSIBLE_REMOTE_TEMP": str(remote_tmp),
    }
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ansible-playbook: version probe failed ({exc})"

    stdout_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    stderr_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    if proc.returncode != 0 or not stdout_lines:
        detail = (
            stderr_lines[-1]
            if stderr_lines
            else (stdout_lines[-1] if stdout_lines else "no output")
        )
        return f"ansible-playbook: version probe failed (exit {proc.returncode}: {detail})"

    header = stdout_lines[0]
    py_ver = next(
        (
            line.split("=", 1)[1].strip().split()[0]
            for line in stdout_lines[1:]
            if line.lower().startswith("python version") and "=" in line
        ),
        None,
    )
    if py_ver:
        return f"ansible-playbook: {header} (Python {py_ver})"
    return f"ansible-playbook: {header}"


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Print the ``ansible-playbook`` engine version once in the unit test session header."""
    if hasattr(config, "workerinput"):
        return []
    return [_probe_ansible_playbook_header(config)]


@pytest.fixture(scope="session")
def _runtime_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("runtime")


@pytest.fixture(autouse=True)
def _private_runtime_dir(_runtime_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that calls compose() makes no directory in the user's runtime directory.

    compose() creates the station's runtime directory and exports its path;
    the export is undone after each test.
    """
    monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(_runtime_dir))


@pytest.fixture(autouse=True)
def _no_pause_before_conversion_reboots(monkeypatch: pytest.MonkeyPatch) -> None:
    """The conversion tool leaves its last lines on the screen for a while; a test does not wait."""
    common = sys.modules.get("_convert.common")
    if common is not None:
        monkeypatch.setattr(common, "REBOOT_NOTICE_S", 0.0)


_BLOCKED_PROVISION_TOOLS: frozenset[str] = frozenset(
    {"sudo", "umount", "udisksctl", "rpiboot", "blockdev"}
)
_SAFE_DEV_EXACT: frozenset[str] = frozenset(
    {
        "/dev/null",
        "/dev/zero",
        "/dev/urandom",
        "/dev/random",
        "/dev/full",
        "/dev/tty",
        "/dev/ptmx",
        "/dev/stdin",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/shm",
    }
)
_SAFE_DEV_PREFIXES: tuple[str, ...] = ("/dev/shm/", "/dev/fd/", "/dev/pts/")


def _extract_cmd_tokens(args: Any) -> list[str]:
    if isinstance(args, (str, bytes)):
        text = os.fsdecode(args)
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()
    if isinstance(args, os.PathLike):
        return [os.fsdecode(args)]
    return [os.fsdecode(item) for item in args]


def _is_test_fake_binary(token: str, *, env: Any, basetemp: Path) -> bool:
    """Return True only if *token* resolves to a test-created stand-in inside *basetemp*."""
    search_path: str | None = None
    if isinstance(env, dict):
        raw_path = env.get("PATH")
        if isinstance(raw_path, str):
            search_path = raw_path
    resolved = token if os.sep in token else shutil.which(token, path=search_path)
    if not resolved:
        return False
    try:
        resolved_path = Path(resolved).resolve()
        base_resolved = basetemp.resolve()
        return resolved_path.is_file() and resolved_path.is_relative_to(base_resolved)
    except OSError:
        return False


def _check_blocked_tool(args: Any, executable: Any, *, env: Any, basetemp: Path) -> None:
    candidates: list[tuple[str, str]] = []
    if executable is not None:
        exec_str = os.fsdecode(executable)
        candidates.append((Path(exec_str).name, exec_str))
    tokens = _extract_cmd_tokens(args)
    if tokens:
        first_name = Path(tokens[0]).name
        candidates.append((first_name, tokens[0]))
        # Also catch wrapper invocations like `env sudo ...` or `timeout 30 rpiboot ...`.
        if first_name in {"env", "timeout"}:
            for tok in tokens[1:]:
                if tok.startswith("-") or "=" in tok:
                    continue
                if first_name == "timeout" and tok.replace(".", "", 1).isdigit():
                    continue
                candidates.append((Path(tok).name, tok))
                break
    for name, raw_tok in candidates:
        if name in _BLOCKED_PROVISION_TOOLS and not _is_test_fake_binary(
            raw_tok, env=env, basetemp=basetemp
        ):
            raise AssertionError(
                f"provision unit test attempted to start real privileged tool {name!r}: {tokens!r}"
            )


def _check_not_dev_block_device(path: Any) -> None:
    if isinstance(path, int):
        return
    raw = os.fsdecode(path)
    try:
        st = os.stat(raw)
    except OSError:
        st = None
    if st is not None and stat.S_ISBLK(st.st_mode):
        raise AssertionError(
            f"provision unit test attempted to open block device below /dev: {raw!r}"
        )
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = raw
    for candidate in (raw, resolved):
        if not candidate.startswith("/dev/"):
            continue
        if candidate in _SAFE_DEV_EXACT or candidate.startswith(_SAFE_DEV_PREFIXES):
            continue
        if st is not None and not stat.S_ISBLK(st.st_mode):
            continue
        raise AssertionError(
            f"provision unit test attempted to open block device below /dev: {raw!r}"
        )


@pytest.fixture(autouse=True)
def _block_real_devices_and_privileged_tools_in_provision_tests(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """R11: fail any provision unit test that tries to run real privileged tools or open /dev."""
    if not request.path.name.startswith("test_provision_"):
        return

    basetemp = tmp_path_factory.getbasetemp()
    orig_popen_init = subprocess.Popen.__init__
    orig_os_open = os.open
    orig_io_open = io.open

    def _guarded_popen_init(self: Any, args: Any, *pargs: Any, **kwargs: Any) -> None:
        _check_blocked_tool(
            args, kwargs.get("executable"), env=kwargs.get("env"), basetemp=basetemp
        )
        orig_popen_init(self, args, *pargs, **kwargs)

    def _guarded_os_open(path: Any, flags: int, *pargs: Any, **kwargs: Any) -> int:
        _check_not_dev_block_device(path)
        return orig_os_open(path, flags, *pargs, **kwargs)

    def _guarded_open(file: Any, *pargs: Any, **kwargs: Any) -> Any:
        _check_not_dev_block_device(file)
        return orig_io_open(file, *pargs, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", _guarded_popen_init)
    monkeypatch.setattr(os, "open", _guarded_os_open)
    monkeypatch.setattr(io, "open", _guarded_open)
    monkeypatch.setattr(builtins, "open", _guarded_open)
