"""Container-free integration tests for Station API native readiness (R3, S7-2, S7-3).

Verifies:
1. Redis-free ``create_app`` lifespan startup with ``FileStatusSource`` +
   ``JournaldLogHub``, zero Redis attempts/warnings, and ``sd_notify``
   ``READY=1`` / ``WATCHDOG=1`` / ``STOPPING=1`` over a real ``AF_UNIX``
   ``NOTIFY_SOCKET``.
2. Real ``python -m silvasonic.api`` subprocess bound to ``127.0.0.1:<port>``
   from a working directory outside the git checkout, with
   ``SILVASONIC_DEVELOPMENT_MODE=false``, ``SILVASONIC_DATA_ROOT``,
   ``SILVASONIC_API_CONTRACT_PATH``, ``SILVASONIC_REDIS_URL=""``,
   ``SILVASONIC_JOURNALCTL_BIN``, and ``NOTIFY_SOCKET`` — proving:
   - ``READY=1`` arrives only after Uvicorn is serving on loopback,
   - ``GET /healthy``, ``GET /api/v1/station/metrics`` (contract loaded outside repo),
     and ``GET /api/v1/logs`` succeed immediately,
   - ``SIGTERM`` sends ``STOPPING=1`` and exits ``0`` or ``-SIGTERM``
     (Uvicorn's ``capture_signals`` re-raises the caught signal after shutdown),
   - every line written to stdout/stderr is valid JSON with zero Redis warnings,
   - the fake ``journalctl`` child is cleanly reaped (no zombie).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import structlog
from silvasonic.api.app import create_app
from silvasonic.api.heartbeats import FileStatusSource
from silvasonic.api.logs_journald import JournaldLogHub
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.migrate import migrate

REPO_ROOT = Path(__file__).resolve().parents[4]
DEADLINE_S = 60.0


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _migrate_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        migrate(con)
    finally:
        con.close()


def _recv_datagram(sock: socket.socket, timeout: float = DEADLINE_S) -> bytes:
    sock.settimeout(timeout)
    return sock.recv(1024)


async def _wait_for_datagram_async(
    sock: socket.socket, expected: bytes, *, timeout: float = DEADLINE_S
) -> list[bytes]:
    loop = asyncio.get_running_loop()
    sock.setblocking(False)
    seen: list[bytes] = []
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            pytest.fail(f"Timed out waiting for {expected!r}; received {seen!r}")
        msg = await asyncio.wait_for(loop.sock_recv(sock, 1024), timeout=remaining)
        seen.append(msg)
        if msg == expected:
            return seen


def _wait_for_datagram_sync(
    sock: socket.socket, expected: bytes, *, timeout: float = DEADLINE_S
) -> list[bytes]:
    seen: list[bytes] = []
    sock.settimeout(timeout)
    while True:
        msg = sock.recv(1024)
        seen.append(msg)
        if msg == expected:
            return seen


def _assert_pid_reaped(pid: int) -> None:
    """Verify *pid* has exited and been reaped (not alive and not a zombie)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    pytest.fail(f"child pid {pid} still exists in process table (alive or zombie)")


@pytest.fixture
def short_tmp_dir() -> Iterator[Path]:
    """Short clone-local directory so AF_UNIX socket paths stay under 108 bytes."""
    tmp_root = Path.cwd() / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="api-", dir=tmp_root) as raw_dir:
        yield Path(raw_dir)


def _subprocess_env(extra: dict[str, str]) -> dict[str, str]:
    pythonpath_parts = [
        str(REPO_ROOT / "packages" / "core" / "src"),
        str(REPO_ROOT / "packages" / "apikit" / "src"),
        str(REPO_ROOT / "services" / "api" / "src"),
    ]
    env = {
        key: val
        for key, val in os.environ.items()
        if not key.startswith("SILVASONIC_")
        and key not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")
    }
    env["PYTHONPATH"] = ":".join(pythonpath_parts)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra)
    return env


@pytest.mark.integration
class TestRedisFreeLifespanAndSdNotify:
    """Lifespan startup without Redis wires FileStatusSource + JournaldLogHub + sd_notify."""

    async def test_redis_free_lifespan_zero_redis_and_sd_notify_lifecycle(
        self,
        tmp_path: Path,
        short_tmp_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_root = tmp_path / "data"
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        _migrate_db(data_root / "database" / "silvasonic.db")

        fake_journalctl = _write_executable(
            tmp_path / "fake_journalctl.py",
            """
import json, signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if "--follow" not in sys.argv[1:]:
    sys.exit(0)
sys.stdout.write(json.dumps({
    "_SYSTEMD_UNIT": "silvasonic-api.service",
    "PRIORITY": "6",
    "MESSAGE": "journal-ready",
}) + "\\n")
sys.stdout.flush()
while True:
    time.sleep(0.1)
""",
        )

        notify_path = str(short_tmp_dir / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)

            monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(data_root))
            monkeypatch.delenv("SILVASONIC_DB_PATH", raising=False)
            monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
            monkeypatch.setenv("SILVASONIC_REDIS_URL", "")
            monkeypatch.setenv("SILVASONIC_JOURNALCTL_BIN", str(fake_journalctl))
            monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
            monkeypatch.setenv("WATCHDOG_USEC", "400000")
            monkeypatch.delenv("WATCHDOG_PID", raising=False)

            def _forbid_redis(*args: object, **kwargs: object) -> object:
                pytest.fail(f"Unexpected Redis call in Redis-free mode: {args!r} {kwargs!r}")

            settings = ApiSettings(HEARTBEAT_INTERVAL_S=0.2)
            assert data_root / "recorder" == settings.API_STORAGE_PATH
            assert data_root / "recorder" == settings.API_RECORDINGS_PATH
            assert data_root == settings.API_ANALYZER_WORKSPACES_PATH

            with (
                patch("silvasonic.core.service_context.configure_logging"),
                patch(
                    "silvasonic.core.service_context.get_redis_connection",
                    side_effect=_forbid_redis,
                ),
                patch("redis.asyncio.Redis.from_url", side_effect=_forbid_redis),
                structlog.testing.capture_logs() as captured,
            ):
                app = create_app(settings)
                assert isinstance(app.state.status_source, FileStatusSource)
                assert isinstance(app.state.log_hub, JournaldLogHub)

                async with app.router.lifespan_context(app):
                    ready_msgs = await _wait_for_datagram_async(notify_sock, b"READY=1")
                    # The watchdog task runs during the startup: a slow host pings first.
                    assert set(ready_msgs[:-1]) <= {b"WATCHDOG=1"}, ready_msgs
                    await _wait_for_datagram_async(notify_sock, b"WATCHDOG=1")
                    assert (runtime_dir / "api" / "status.json").is_file()

                stop_msgs = await _wait_for_datagram_async(notify_sock, b"STOPPING=1")
                assert stop_msgs[-1] == b"STOPPING=1"

            redis_warnings = [
                event
                for event in captured
                if "redis" in str(event.get("event", "")).lower()
                and event.get("log_level") in ("warning", "error")
            ]
            assert redis_warnings == []


@pytest.mark.integration
class TestNativeApiSubprocess:
    """Full ``python -m silvasonic.api`` subprocess in native systemd mode."""

    def test_loopback_bind_json_uvicorn_contract_outside_checkout_and_sd_notify(
        self,
        tmp_path: Path,
        short_tmp_dir: Path,
    ) -> None:
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        data_root = outside_dir / "data"
        runtime_dir = outside_dir / "run"
        runtime_dir.mkdir()
        (data_root / "recorder").mkdir(parents=True)
        _migrate_db(data_root / "database" / "silvasonic.db")

        contract_copy = outside_dir / "share" / "openapi.yaml"
        contract_copy.parent.mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "docs" / "api" / "openapi.yaml", contract_copy)

        journal_pid_file = outside_dir / "journalctl.pid"
        fake_journalctl = _write_executable(
            outside_dir / "fake_journalctl.py",
            f"""
import json, os, signal, sys, time
from pathlib import Path

if "--follow" not in sys.argv[1:]:
    sys.exit(0)
Path({str(journal_pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
sys.stdout.write(json.dumps({{
    "_SYSTEMD_UNIT": "silvasonic-recorder@0869-0389-TEST0001.service",
    "__REALTIME_TIMESTAMP": "1765533540000000",
    "PRIORITY": "6",
    "MESSAGE": json.dumps({{
        "timestamp": "2026-12-12T09:59:00.000000Z",
        "level": "info",
        "event": "native.recorder.started",
    }}),
}}) + "\\n")
sys.stdout.flush()
while True:
    time.sleep(0.1)
""",
        )

        port = _free_tcp_port()
        notify_path = str(short_tmp_dir / "api-notify.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_sock:
            notify_sock.bind(notify_path)

            env = _subprocess_env(
                {
                    "SILVASONIC_DEVELOPMENT_MODE": "false",
                    "SILVASONIC_API_HOST": "127.0.0.1",
                    "SILVASONIC_API_PORT": str(port),
                    "SILVASONIC_REDIS_URL": "",
                    "SILVASONIC_DATA_ROOT": str(data_root),
                    "SILVASONIC_RUNTIME_PATH": str(runtime_dir),
                    "SILVASONIC_API_CONTRACT_PATH": str(contract_copy),
                    "SILVASONIC_JOURNALCTL_BIN": str(fake_journalctl),
                    "NOTIFY_SOCKET": notify_path,
                }
            )
            proc = subprocess.Popen(
                [sys.executable, "-m", "silvasonic.api"],
                cwd=str(outside_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                # 1. READY=1 must arrive strictly after Uvicorn bound 127.0.0.1:<port>.
                assert _recv_datagram(notify_sock, timeout=DEADLINE_S) == b"READY=1"

                # 2. Immediately serve requests over 127.0.0.1:<port>.
                base_url = f"http://127.0.0.1:{port}"
                with httpx.Client(base_url=base_url, timeout=5.0, trust_env=False) as client:
                    healthy_resp = client.get("/healthy")
                    assert healthy_resp.status_code == 200
                    assert healthy_resp.json() == {"status": "ok", "service": "api"}

                    # Contract loaded cleanly from SILVASONIC_API_CONTRACT_PATH outside checkout.
                    planned_resp = client.get("/api/v1/station/metrics")
                    assert planned_resp.status_code == 404
                    assert planned_resp.json()["code"] == "module_unavailable"

                    # Logs served from journald backend without Redis once fake child emits.
                    messages: list[str] = []
                    for _ in range(100):
                        logs_resp = client.get("/api/v1/logs")
                        if logs_resp.status_code == 200:
                            messages = [item["message"] for item in logs_resp.json()["items"]]
                            if "native.recorder.started" in messages:
                                break
                        time.sleep(0.05)
                    assert "native.recorder.started" in messages

                # 3. SIGTERM -> STOPPING=1 and clean Uvicorn shutdown (exits 0 or -SIGTERM).
                proc.send_signal(signal.SIGTERM)
                stop_msgs = _wait_for_datagram_sync(notify_sock, b"STOPPING=1", timeout=DEADLINE_S)
                assert stop_msgs[-1] == b"STOPPING=1"
                stdout, stderr = proc.communicate(timeout=DEADLINE_S)
                assert proc.returncode in (0, -signal.SIGTERM), (
                    f"rc={proc.returncode}\nstdout={stdout}\nstderr={stderr}"
                )
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                out, err = proc.communicate(timeout=5.0)
                print(f"SUBPROCESS rc={proc.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{err}")
                raise

        # 4. Every non-empty line printed to stdout/stderr must be valid JSON with zero Redis noise.
        all_lines = [line for line in (stdout + "\n" + stderr).splitlines() if line.strip()]
        assert all_lines, "expected structured JSON log lines from API subprocess"
        parsed_records: list[dict[str, object]] = []
        for raw_line in all_lines:
            record = json.loads(raw_line)
            assert isinstance(record, dict), f"expected JSON object, got {raw_line!r}"
            parsed_records.append(record)
        assert any(rec.get("logger") == "uvicorn.error" for rec in parsed_records)
        assert not any(
            "redis" in str(rec.get("event", "")).lower()
            and rec.get("level") in ("warning", "error")
            for rec in parsed_records
        )

        # 5. Fake journalctl child must be reaped (no zombie).
        journal_pid = int(journal_pid_file.read_text(encoding="utf-8").strip())
        _assert_pid_reaped(journal_pid)

    def test_invalid_settings_in_prod_mode_emits_single_json_line_on_stderr(
        self, tmp_path: Path
    ) -> None:
        """Subprocess with invalid settings and DEVELOPMENT_MODE=false logs 1 JSON line (L4)."""
        secret_bad = "secret-invalid-proxy-token-99"
        env = _subprocess_env(
            {
                "SILVASONIC_DEVELOPMENT_MODE": "false",
                "SILVASONIC_API_TRUSTED_PROXIES": secret_bad,
            }
        )
        result = subprocess.run(
            [sys.executable, "-m", "silvasonic.api"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            env=env,
            timeout=DEADLINE_S,
            check=False,
        )
        assert result.returncode == 3
        assert result.stdout == ""
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        assert len(lines) == 1, f"expected one JSON line on stderr, got: {result.stderr!r}"
        record = json.loads(lines[0])
        assert record["event"] == "api.invalid_configuration"
        assert record["level"] == "error"
        assert record["service"] == "api"
        assert any(
            err["field"] == "SILVASONIC_API_TRUSTED_PROXIES" and err["message"]
            for err in record["errors"]
        )
        assert secret_bad not in result.stderr
        assert "Traceback" not in result.stderr
