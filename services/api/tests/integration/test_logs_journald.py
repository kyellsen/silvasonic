"""Container-free integration tests for journald ``LogHub`` and HTTP/SSE log routes (R2).

Spawns a real Python stand-in via ``SILVASONIC_JOURNALCTL_BIN`` emitting historical
and live ``journalctl --output=json`` entries, exercising:
- ``GET /api/v1/logs`` filtering (``component_id``, ``min_level``, ``q``) and cursor paging.
- ``GET /api/v1/logs/stream`` SSE live delivery, heartbeats, and ``429`` stream cap.
- Subprocess crash -> ``503 log_source_unavailable`` -> reconnect recovery.
- Bounded reconnect backoff against an immediate-exit crash loop (Chief addendum #3).
- Bare executable name resolved once at start and minimal child environment.
- Clean subprocess termination and reaping on ``app`` shutdown (zero zombie children).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest
import structlog
import yaml
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from silvasonic.api.app import create_app
from silvasonic.api.logs import HEARTBEAT_COMMENT, STREAM_OPENING
from silvasonic.api.logs_journald import JournaldLogHub, journalctl_args
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine

from .test_contract import CONTRACT_FILE, FORMATS, assert_conforms

#: Generous upper bound for awaited test events (never fails on slow CI).
DEADLINE_S = 10.0


@dataclass
class OpenStream:
    """One raw ASGI ``GET /logs/stream`` connection under test control."""

    task: asyncio.Task[None]
    sent: asyncio.Queue[dict[str, Any]]
    gone: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> dict[str, Any]:
        async with asyncio.timeout(DEADLINE_S):
            return await self.sent.get()

    async def chunk(self) -> bytes:
        async with asyncio.timeout(DEADLINE_S):
            msg = await self.sent.get()
        assert msg["type"] == "http.response.body"
        return bytes(msg.get("body", b""))

    async def finished(self) -> None:
        async with asyncio.timeout(DEADLINE_S):
            await self.task


def open_stream(app: FastAPI, query: str = "") -> OpenStream:
    sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    gone = asyncio.Event()
    requested = False

    async def receive() -> dict[str, Any]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        await sent.put(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/logs/stream",
        "raw_path": b"/api/v1/logs/stream",
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(b"host", b"station")],
        "client": ("127.0.0.1", 50000),
        "server": ("station", 80),
    }
    task = asyncio.create_task(cast(Any, app)(scope, receive, send))
    return OpenStream(task=task, sent=sent, gone=gone)


async def close_stream(stream: OpenStream) -> None:
    stream.gone.set()
    await stream.finished()


async def get(app: FastAPI, path: str, **params: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
        return await client.get(path, params=params)


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    return yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))


def assert_log_line(contract: dict[str, Any], document: object) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "components": contract["components"],
        "$ref": "#/components/schemas/LogLine",
    }
    errors = list(Draft202012Validator(schema, format_checker=FORMATS).iter_errors(document))
    assert not errors, [error.message for error in errors]


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _assert_pid_reaped(pid: int) -> None:
    """Verify *pid* has exited and been reaped (not alive and not a zombie)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    pytest.fail(f"child pid {pid} still exists in process table (alive or zombie)")


async def _wait_for_condition(predicate: Any, *, timeout_s: float = DEADLINE_S) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            pytest.fail("Timed out waiting for condition")
        await asyncio.sleep(0.02)


@pytest.mark.integration
class TestJournaldLogHubIntegration:
    """Real subprocess streaming with fake ``journalctl`` scripts."""

    async def test_historical_live_filtering_pagination_sse_and_clean_reap(
        self,
        tmp_path: Path,
        contract: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fake journalctl streams historical + live lines; shutdown reaps the child."""
        # Confirm parent secrets are NOT leaked into the journalctl child environment.
        monkeypatch.setenv("SILVASONIC_TEST_SECRET", "must-not-leak")
        argv_file = tmp_path / "argv.json"
        env_file = tmp_path / "env.json"
        pid_file = tmp_path / "pid.txt"
        trigger_live = tmp_path / "emit_live"

        fake_bin = _write_executable(
            tmp_path / "fake_journalctl.py",
            f"""
import json, os, signal, sys, time
from pathlib import Path

if "--follow" not in sys.argv[1:]:
    sys.exit(0)

Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
Path({str(env_file)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")

def _on_term(_signum, _frame):
    sys.exit(0)

signal.signal(signal.SIGTERM, _on_term)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

# Historical lines: Rust recorder JSON, API structlog JSON, bats raw traceback,
# an injected non-Silvasonic host unit, and an oversized line (> 64 KiB).
emit({{
    "_SYSTEMD_UNIT": "silvasonic-recorder@0869-0389-TEST0001.service",
    "__REALTIME_TIMESTAMP": "1765533540000000",
    "PRIORITY": "6",
    "MESSAGE": json.dumps({{
        "timestamp": "2026-12-12T09:59:00.000000Z",
        "level": "info",
        "event": "segment.promoted",
        "stream": "raw",
        "total": 1,
    }}),
}})
emit({{
    "_SYSTEMD_UNIT": "silvasonic-api.service",
    "__REALTIME_TIMESTAMP": "1765533550000000",
    "PRIORITY": "4",
    "MESSAGE": json.dumps({{
        "timestamp": "2026-12-12T09:59:10.000000Z",
        "level": "warning",
        "event": "Disk check warning",
        "logger": "silvasonic.api.storage",
    }}),
}})
emit({{
    "_SYSTEMD_UNIT": "silvasonic-bats.service",
    "__REALTIME_TIMESTAMP": "1765533560000000",
    "PRIORITY": "3",
    "MESSAGE": "Traceback (most recent call last): disk FULL",
}})
emit({{
    "_SYSTEMD_UNIT": "sshd.service",
    "__REALTIME_TIMESTAMP": "1765533565000000",
    "PRIORITY": "6",
    "MESSAGE": "Accepted publickey for root",
}})
sys.stdout.write(
    '{{"_SYSTEMD_UNIT":"silvasonic-api.service","MESSAGE":"' + ("x" * 70000) + '"}}\\n'
)
sys.stdout.flush()

# Wait for test trigger to emit live lines.
trigger = Path({str(trigger_live)!r})
while not trigger.exists():
    time.sleep(0.02)

emit({{
    "_SYSTEMD_UNIT": "silvasonic-controller.service",
    "__REALTIME_TIMESTAMP": "1765533570000000",
    "PRIORITY": "6",
    "MESSAGE": json.dumps({{
        "timestamp": "2026-12-12T09:59:30.000000Z",
        "level": "info",
        "event": "controller.heartbeat",
    }}),
}})
emit({{
    "_SYSTEMD_UNIT": "silvasonic-recorder@0869-0389-TEST0001.service",
    "__REALTIME_TIMESTAMP": "1765533580000000",
    "PRIORITY": "3",
    "MESSAGE": json.dumps({{
        "timestamp": "2026-12-12T09:59:40.000000Z",
        "level": "error",
        "event": "capture.xrun",
        "delta": 2,
    }}),
}})

while True:
    time.sleep(0.1)
""",
        )

        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            capacity=20,
            max_streams=2,
            heartbeat_s=0.1,
            retry_delays_s=(0.05,),
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(engine=engine, log_hub=hub)
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            await _wait_for_condition(lambda: len(hub.recent()) >= 3 and hub.rejected >= 2)

            # Verify exact argv vector and minimal child environment.
            assert tuple(json.loads(argv_file.read_text(encoding="utf-8"))) == journalctl_args(20)
            child_env = json.loads(env_file.read_text(encoding="utf-8"))
            assert "SILVASONIC_TEST_SECRET" not in child_env
            assert not any(k.startswith("SILVASONIC_") for k in child_env)

            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # 1. GET /api/v1/logs — newest first, OpenAPI conformance, sshd excluded.
            resp = await get(app, "/api/v1/logs")
            assert resp.status_code == 200
            assert_conforms(contract, resp)
            items = resp.json()["items"]
            assert [item["component_id"] for item in items] == [
                "bats",
                "api",
                "recorder:0869-0389-TEST0001",
            ]
            assert all("sshd" not in item["component_id"] for item in items)

            # 2. Filtering: component_id (prefix + exact), min_level, q.
            rec_resp = await get(app, "/api/v1/logs", component_id="recorder")
            assert [i["message"] for i in rec_resp.json()["items"]] == ["segment.promoted"]

            err_resp = await get(app, "/api/v1/logs", min_level="error")
            assert [i["component_id"] for i in err_resp.json()["items"]] == ["bats"]

            q_resp = await get(app, "/api/v1/logs", q="disk full")
            assert [i["component_id"] for i in q_resp.json()["items"]] == ["bats"]

            # 3. Cursor pagination.
            page1 = (await get(app, "/api/v1/logs", limit=2)).json()
            assert len(page1["items"]) == 2
            assert page1["next_cursor"] is not None
            page2 = (await get(app, "/api/v1/logs", limit=2, cursor=page1["next_cursor"])).json()
            assert [i["message"] for i in page2["items"]] == ["segment.promoted"]
            assert page2["next_cursor"] is None

            # 4. SSE live stream with filter + heartbeat + 429 stream cap.
            stream = open_stream(app, "min_level=error")
            start_msg = await stream.start()
            assert start_msg["status"] == 200
            headers = dict(start_msg["headers"])
            assert headers[b"content-type"].startswith(b"text/event-stream")
            assert headers[b"cache-control"] == b"no-store"
            assert headers[b"x-accel-buffering"] == b"no"
            assert await stream.chunk() == STREAM_OPENING

            second = open_stream(app)
            assert (await second.start())["status"] == 200
            assert await second.chunk() == STREAM_OPENING

            refused = await get(app, "/api/v1/logs/stream")
            assert refused.status_code == 429
            assert_conforms(contract, refused)

            # Trigger live lines: filtered stream gets only capture.xrun (error), not info.
            trigger_live.write_text("go", encoding="utf-8")
            got_xrun = False
            got_heartbeat = False
            async with asyncio.timeout(DEADLINE_S):
                while not (got_xrun and got_heartbeat):
                    chunk = await stream.chunk()
                    for part in chunk.split(b"\n\n"):
                        if not part:
                            continue
                        if part + b"\n\n" == HEARTBEAT_COMMENT:
                            got_heartbeat = True
                        elif part.startswith(b"data: "):
                            line_doc = json.loads(part.removeprefix(b"data: "))
                            assert_log_line(contract, line_doc)
                            assert line_doc["component_id"] == "recorder:0869-0389-TEST0001"
                            assert line_doc["message"] == "capture.xrun"
                            assert line_doc["level"] == "error"
                            got_xrun = True

            await close_stream(stream)
            await close_stream(second)
            assert hub.stream_count == 0
        finally:
            await hub.stop()
            await engine.dispose()

        # 5. Child process must be cleanly terminated and reaped (no zombie).
        _assert_pid_reaped(child_pid)

    async def test_subprocess_crash_returns_503_and_recovers_on_reconnect(
        self, tmp_path: Path, contract: dict[str, Any]
    ) -> None:
        """A crashing journalctl triggers 503 + ends streams, then reconnects cleanly."""
        starts_file = tmp_path / "starts.txt"
        pids_file = tmp_path / "pids.txt"
        crash_first = tmp_path / "crash_first"
        allow_second = tmp_path / "allow_second"

        fake_bin = _write_executable(
            tmp_path / "flaky_journalctl.py",
            f"""
import json, os, signal, sys, time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

if "--follow" not in sys.argv[1:]:
    if Path({str(crash_first)!r}).exists() and not Path({str(allow_second)!r}).exists():
        sys.exit(1)
    sys.exit(0)

starts_path = Path({str(starts_file)!r})
count = int(starts_path.read_text(encoding="utf-8")) + 1 if starts_path.exists() else 1
starts_path.write_text(str(count), encoding="utf-8")

with Path({str(pids_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")

def emit(msg):
    sys.stdout.write(json.dumps({{
        "_SYSTEMD_UNIT": "silvasonic-api.service",
        "PRIORITY": "6",
        "MESSAGE": msg,
    }}) + "\\n")
    sys.stdout.flush()

if count == 1:
    emit("first-run-line")
    while not Path({str(crash_first)!r}).exists():
        time.sleep(0.02)
    sys.stderr.write("simulated journalctl crash\\n")
    sys.stderr.flush()
    sys.exit(1)

if not Path({str(allow_second)!r}).exists():
    sys.exit(1)

emit("recovered-run-line")
while True:
    time.sleep(0.1)
""",
        )

        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            capacity=20,
            retry_delays_s=(0.05, 0.05),
            startup_grace_s=0.05,
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(engine=engine, log_hub=hub)
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            await _wait_for_condition(
                lambda: any(e.line.message == "first-run-line" for e in hub.recent())
            )

            stream = open_stream(app)
            assert (await stream.start())["status"] == 200
            assert await stream.chunk() == STREAM_OPENING

            # Crash child #1; child #2 fails until allow_second exists -> 503.
            crash_first.write_text("boom", encoding="utf-8")
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available(False)
            assert await stream.chunk() == b""
            await stream.finished()

            for path in ("/api/v1/logs", "/api/v1/logs/stream"):
                resp = await get(app, path)
                assert resp.status_code == 503, path
                assert resp.json()["code"] == "log_source_unavailable"
                assert resp.headers["retry-after"] == "5"
                assert_conforms(contract, resp)

            # Permit recovery on next reconnect attempt.
            allow_second.write_text("ok", encoding="utf-8")
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            await _wait_for_condition(
                lambda: any(e.line.message == "recovered-run-line" for e in hub.recent())
            )

            resp = await get(app, "/api/v1/logs")
            assert resp.status_code == 200
            assert "recovered-run-line" in [i["message"] for i in resp.json()["items"]]
        finally:
            await hub.stop()
            await engine.dispose()

        pids = [int(p) for p in pids_file.read_text(encoding="utf-8").splitlines() if p.strip()]
        assert len(pids) >= 2
        for pid in pids:
            _assert_pid_reaped(pid)

    async def test_immediate_exit_loop_uses_bounded_backoff_without_spinning(
        self, tmp_path: Path
    ) -> None:
        """A fake journalctl exiting immediately backs off instead of spinning (Addendum #3)."""
        starts_file = tmp_path / "crash_starts.log"
        fake_bin = _write_executable(
            tmp_path / "exit_immediately.py",
            f"""
import sys
from pathlib import Path

with Path({str(starts_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write("1\\n")
sys.stderr.write("permission denied\\n")
sys.exit(1)
""",
        )

        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            retry_delays_s=(0.2, 0.4, 0.8),
            startup_grace_s=0.05,
            stable_uptime_s=5.0,
        )
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available(False)
            # Over 0.45 s with delays (0.2, 0.4, 0.8), at most 3 starts may happen.
            await asyncio.sleep(0.45)
            assert not hub.available
        finally:
            await hub.stop()

        starts = len(starts_file.read_text(encoding="utf-8").splitlines())
        assert 1 <= starts <= 3, f"expected bounded backoff starts (1..3), got {starts}"

    async def test_bare_name_resolved_once_at_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bare executable name is resolved once at start and reused across reconnects."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        starts_file = tmp_path / "once_starts.txt"
        crash_first = tmp_path / "crash_first"
        _write_executable(
            bin_dir / "fake-journalctl-once",
            f"""
import json, signal, sys, time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

if "--follow" not in sys.argv[1:]:
    sys.exit(0)

p = Path({str(starts_file)!r})
n = int(p.read_text(encoding="utf-8")) + 1 if p.exists() else 1
p.write_text(str(n), encoding="utf-8")

sys.stdout.write(json.dumps({{
    "_SYSTEMD_UNIT": "silvasonic-api.service",
    "PRIORITY": "6",
    "MESSAGE": f"start-{{n}}",
}}) + "\\n")
sys.stdout.flush()

if n == 1:
    while not Path({str(crash_first)!r}).exists():
        time.sleep(0.02)
    sys.exit(1)

while True:
    time.sleep(0.1)
""",
        )
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

        hub = JournaldLogHub(
            journalctl_bin="fake-journalctl-once",
            retry_delays_s=(0.05,),
        )
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            await _wait_for_condition(
                lambda: any(e.line.message == "start-1" for e in hub.recent())
            )
            # Clear PATH after start(): reconnect must still work via cached absolute path.
            monkeypatch.setenv("PATH", "")
            crash_first.write_text("go", encoding="utf-8")
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available(False)
                await hub.wait_available()
            await _wait_for_condition(
                lambda: hub.available and any(e.line.message == "start-2" for e in hub.recent())
            )
        finally:
            await hub.stop()

    @pytest.mark.parametrize("honours_after_cursor", [True, False])
    async def test_crash_and_recover_never_duplicates_entries_or_stream_events(
        self, tmp_path: Path, honours_after_cursor: bool
    ) -> None:
        """Restart uses --after-cursor and deduplicates even if journalctl replays (L1)."""
        starts_file = tmp_path / "starts.txt"
        argvs_file = tmp_path / "argvs.jsonl"
        crash_first = tmp_path / "crash_first"
        emit_third = tmp_path / "emit_third"

        fake_bin = _write_executable(
            tmp_path / "cursor_journalctl.py",
            f"""
import json, signal, sys, time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

# Non-following probe call exits cleanly to prove history access.
if "--follow" not in sys.argv[1:]:
    sys.exit(0)

with Path({str(argvs_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

starts_path = Path({str(starts_file)!r})
run_no = int(starts_path.read_text(encoding="utf-8")) + 1 if starts_path.exists() else 1
starts_path.write_text(str(run_no), encoding="utf-8")

after_cursor = None
for arg in sys.argv[1:]:
    if arg.startswith("--after-cursor="):
        after_cursor = arg.split("=", 1)[1]

history = [
    ("s=c;i=1", "entry-1"),
    ("s=c;i=2", "entry-2"),
]

def emit(cursor, msg):
    sys.stdout.write(json.dumps({{
        "__CURSOR": cursor,
        "_SYSTEMD_UNIT": "silvasonic-api.service",
        "PRIORITY": "6",
        "MESSAGE": msg,
    }}) + "\\n")
    sys.stdout.flush()

honours = {honours_after_cursor!r}
if run_no == 1:
    for cur, msg in history:
        emit(cur, msg)
    while not Path({str(crash_first)!r}).exists():
        time.sleep(0.02)
    sys.exit(1)

# Run 2: either honour --after-cursor (skip history) or ignore it and replay history
# (replaying entry-2 AFTER the client opens an SSE stream to prove streams never get duplicates).
if not honours or after_cursor is None:
    emit("s=c;i=1", "entry-1")
    while not Path({str(emit_third)!r}).exists():
        time.sleep(0.02)
    emit("s=c;i=2", "entry-2")
else:
    seen_target = False
    for cur, msg in history:
        if seen_target:
            emit(cur, msg)
        elif cur == after_cursor:
            seen_target = True
    while not Path({str(emit_third)!r}).exists():
        time.sleep(0.02)

emit("s=c;i=3", "entry-3")
while True:
    time.sleep(0.1)
""",
        )

        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            capacity=20,
            retry_delays_s=(0.05,),
            startup_grace_s=0.05,
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(engine=engine, log_hub=hub)
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            await _wait_for_condition(lambda: len(hub.recent()) == 2)

            crash_first.write_text("crash", encoding="utf-8")
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available(False)
                await hub.wait_available()

            # Open stream right after recovery, then emit a new entry.
            stream = open_stream(app)
            assert (await stream.start())["status"] == 200
            assert await stream.chunk() == STREAM_OPENING

            emit_third.write_text("go", encoding="utf-8")
            received_messages: list[str] = []
            async with asyncio.timeout(DEADLINE_S):
                while "entry-3" not in received_messages:
                    chunk = await stream.chunk()
                    for part in chunk.split(b"\n\n"):
                        if part.startswith(b"data: "):
                            received_messages.append(
                                json.loads(part.removeprefix(b"data: "))["message"]
                            )
            await close_stream(stream)

            # Stream received only the new live entry, never replayed history.
            assert received_messages == ["entry-3"]

            # Buffer holds every entry exactly once (newest first on /logs).
            resp = await get(app, "/api/v1/logs")
            assert resp.status_code == 200
            assert [i["message"] for i in resp.json()["items"]] == [
                "entry-3",
                "entry-2",
                "entry-1",
            ]

            # Restart passed --after-cursor=s=c;i=2.
            argvs = [
                json.loads(line)
                for line in argvs_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            assert len(argvs) >= 2
            assert "--after-cursor=s=c;i=2" in argvs[1]
            assert "-n" not in argvs[1]
        finally:
            await hub.stop()
            await engine.dispose()

    async def test_permission_hint_with_silent_stdout_stays_unavailable_and_logs_hint(
        self, tmp_path: Path
    ) -> None:
        """A journalctl that prints a permission hint and stays silent stays 503 (C1)."""
        pids_file = tmp_path / "perm.pids"
        hint_line = "Hint: You are currently not seeing messages from other users and the system."
        fake_bin = _write_executable(
            tmp_path / "no_perm_journalctl.py",
            f"""
import os, signal, sys, time
from pathlib import Path

with Path({str(pids_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
sys.stderr.write({hint_line!r} + "\\n")
sys.stderr.write("      Users in groups 'adm', 'systemd-journal' can see all messages.\\n")
sys.stderr.flush()
if "--follow" not in sys.argv[1:]:
    sys.exit(0)
while True:
    time.sleep(0.1)
""",
        )

        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            retry_delays_s=(0.5,),
            startup_grace_s=0.05,
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(engine=engine, log_hub=hub)
        with structlog.testing.capture_logs() as logged:
            await hub.start()
            try:
                async with asyncio.timeout(DEADLINE_S):
                    await hub.wait_available(False)
                assert not hub.available
                resp = await get(app, "/api/v1/logs")
                assert resp.status_code == 503
                assert resp.json()["code"] == "log_source_unavailable"
            finally:
                await hub.stop()
                await engine.dispose()

        unavailable_events = [
            ev for ev in logged if ev.get("event") == "api.log_source_unavailable"
        ]
        assert unavailable_events
        assert "not seeing messages from other users" in str(unavailable_events[0].get("error", ""))
        pids = [int(p) for p in pids_file.read_text(encoding="utf-8").splitlines() if p.strip()]
        assert pids
        for pid in pids:
            _assert_pid_reaped(pid)

    async def test_quiet_journal_with_access_becomes_available_after_probe(
        self, tmp_path: Path
    ) -> None:
        """A quiet station with 0 matching lines becomes available only once probe exits 0 (C1)."""
        probe_file = tmp_path / "probe_ran"
        fake_bin = _write_executable(
            tmp_path / "quiet_journalctl.py",
            f"""
import signal, sys, time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if "--follow" not in sys.argv[1:]:
    Path({str(probe_file)!r}).write_text("ok", encoding="utf-8")
    sys.exit(0)
while True:
    time.sleep(0.1)
""",
        )
        hub = JournaldLogHub(
            journalctl_bin=str(fake_bin),
            retry_delays_s=(0.2,),
            startup_grace_s=0.05,
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(engine=engine, log_hub=hub)
        await hub.start()
        try:
            async with asyncio.timeout(DEADLINE_S):
                await hub.wait_available()
            assert probe_file.exists(), "quiet journal must run probe before becoming available"
            resp = await get(app, "/api/v1/logs")
            assert resp.status_code == 200
            assert resp.json()["items"] == []
        finally:
            await hub.stop()
            await engine.dispose()

    async def test_app_lifespan_starts_journald_hub_and_reaps_child_without_af_unix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """App lifespan with fake journalctl reaps child at shutdown without AF_UNIX (L7)."""
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        pid_file = tmp_path / "lifespan_journal.pid"

        fake_bin = _write_executable(
            tmp_path / "lifespan_journalctl.py",
            f"""
import json, os, signal, sys, time
from pathlib import Path

if "--follow" not in sys.argv[1:]:
    sys.exit(0)
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
sys.stdout.write(json.dumps({{
    "__CURSOR": "s=life;i=1",
    "_SYSTEMD_UNIT": "silvasonic-api.service",
    "PRIORITY": "6",
    "MESSAGE": "lifespan-journal-line",
}}) + "\\n")
sys.stdout.flush()
while True:
    time.sleep(0.1)
""",
        )

        settings = ApiSettings(
            REDIS_URL="",
            RUNTIME_PATH=runtime_dir,
            JOURNALCTL_BIN=str(fake_bin),
            API_STORAGE_PATH=tmp_path,
        )
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        app = create_app(settings, engine=engine)
        try:
            # Prevent ServiceContext.setup() from enabling structlog's global
            # cache_logger_on_first_use=True across subsequent tests in the session.
            with patch("silvasonic.core.service_context.configure_logging"):
                async with app.router.lifespan_context(app):
                    assert isinstance(app.state.log_hub, JournaldLogHub)
                    async with asyncio.timeout(DEADLINE_S):
                        await app.state.log_hub.wait_available()
                    await _wait_for_condition(
                        lambda: any(
                            e.line.message == "lifespan-journal-line"
                            for e in app.state.log_hub.recent()
                        )
                    )
                    resp = await get(app, "/api/v1/logs")
                    assert resp.status_code == 200
                    assert [i["message"] for i in resp.json()["items"]] == ["lifespan-journal-line"]
                    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # Lifespan shutdown must have terminated and reaped the journalctl child.
            _assert_pid_reaped(child_pid)
        finally:
            await engine.dispose()
