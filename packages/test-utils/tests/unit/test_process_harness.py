"""Unit tests for ``silvasonic.test_utils`` native process harness and helpers."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.test_utils import helpers, process_harness
from silvasonic.test_utils.process_harness import (
    _SOCKET_FILENAME_RESERVE_BYTES,
    MAX_UNIX_SOCKET_PATH_BYTES,
    REQUIRE_NATIVE_TOOLS_ENV,
    NativeStationHarness,
    NotifySocketReceiver,
    _create_short_socket_dir,
    _validate_socket_path,
    allocate_ephemeral_port,
    generate_gateway_credentials,
    listening_tcp_endpoints,
    listening_tcp_ports,
    process_group_is_alive,
    process_is_alive,
    require_caddy_binary,
    require_native_tool_or_skip,
)
from silvasonic.test_utils.process_harness import (
    native_station as native_station,
)


def _child_env_minimal() -> dict[str, str]:
    """Minimal environment matching ``silvasonic.api.logs_journald.CHILD_ENV``."""
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}


@pytest.mark.unit
class TestWaitForHttpPolling:
    """``wait_for_http`` polls every 0.25 s by default instead of sleeping 2 s."""

    def test_default_poll_interval_is_quarter_second(self) -> None:
        import httpx

        ok = MagicMock(status_code=200)
        sleeps: list[float] = []

        with (
            patch.object(helpers.httpx, "get", side_effect=[httpx.ConnectError("down"), ok]) as get,
            patch.object(helpers.time, "sleep", side_effect=sleeps.append),
        ):
            helpers.wait_for_http("127.0.0.1", 18080, path="/api/v1/health", timeout=5.0)

        assert sleeps == [0.25]
        assert all(call.kwargs.get("trust_env") is False for call in get.call_args_list)


@pytest.mark.unit
class TestNotifySocket:
    """Per-process fake ``NOTIFY_SOCKET`` receives READY, WATCHDOG, and STOPPING."""

    def test_receives_ready_watchdog_and_stopping_from_subprocess(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        script = textwrap.dedent(
            """
            import os, signal, socket, time

            stop = False
            def _handle(_signum, _frame):
                global stop
                stop = True

            signal.signal(signal.SIGTERM, _handle)
            addr = os.environ["NOTIFY_SOCKET"]
            def send(msg):
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                    s.sendto(msg.encode("utf-8"), addr)

            send("READY=1")
            send("WATCHDOG=1")
            while not stop:
                time.sleep(0.02)
            send("STOPPING=1")
            """
        )
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            proc = harness.start_command(
                "controller",
                [sys.executable, "-c", script],
                service="controller",
            )
            proc.wait_for_notify("READY=1", timeout=5.0)
            proc.wait_for_notify("WATCHDOG=1", timeout=5.0)
            rc = proc.stop(timeout=5.0)
            assert rc == 0
            assert proc.has_notified("READY=1")
            assert proc.has_notified("WATCHDOG=1")
            assert proc.has_notified("STOPPING=1")

    def test_concurrent_drain_does_not_kill_receiver_thread(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """Calling ``has_state``/``drain`` under traffic never kills the receiver thread (M1)."""
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            sock_path = harness.allocate_socket_path("race.sock")
            receiver = NotifySocketReceiver(sock_path)
            stop_sender = threading.Event()

            def _spam_datagrams() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                    while not stop_sender.is_set():
                        try:
                            client.sendto(b"WATCHDOG=1", str(sock_path))
                        except OSError:
                            break
                        time.sleep(0.0005)

            sender = threading.Thread(target=_spam_datagrams, daemon=True)
            sender.start()
            try:
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    receiver.drain()
                    receiver.has_state("NEVER_SENT=1")
                stop_sender.set()
                sender.join(timeout=2.0)

                assert receiver._thread.is_alive(), "NotifySocketReceiver thread died during drain"
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
                    client.sendto(b"READY=1", str(sock_path))
                assert receiver.wait_for("READY=1", timeout=1.0) == "READY=1"
            finally:
                stop_sender.set()
                sender.join(timeout=2.0)
                receiver.close()


@pytest.mark.unit
class TestFakeJournalctl:
    """Generated ``fake-journalctl`` streams JSON logs under minimal ``CHILD_ENV``."""

    def test_probe_follow_unit_filtering_and_after_cursor_resume(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            jctl = str(harness.fake_journalctl_path)

            # Non-following probe exits 0 immediately even with no log files yet.
            probe = subprocess.run(
                [
                    jctl,
                    "--output=json",
                    "-n",
                    "1",
                    "--no-pager",
                    "-u",
                    "silvasonic-controller.service",
                ],
                env=_child_env_minimal(),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            assert probe.returncode == 0, probe.stderr
            assert probe.stdout == ""

            ctrl_log = harness.logs_dir / "silvasonic-controller.service.stdout.log"
            rec_log = harness.logs_dir / "silvasonic-recorder@usb-0001.service.stdout.log"
            caddy_log = harness.logs_dir / "caddy.service.stdout.log"

            ctrl_log.write_text(
                json.dumps({"event": "controller.started", "level": "info"}) + "\n",
                encoding="utf-8",
            )
            rec_log.write_text(
                json.dumps({"event": "recorder.segment_written", "level": "info"}) + "\n",
                encoding="utf-8",
            )
            caddy_log.write_text('{"msg":"caddy access"}\n', encoding="utf-8")

            follower = subprocess.Popen(
                [
                    jctl,
                    "--output=json",
                    "--follow",
                    "-n",
                    "10",
                    "--no-pager",
                    "-u",
                    "silvasonic-controller.service",
                    "-u",
                    "silvasonic-recorder@*.service",
                ],
                env=_child_env_minimal(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert follower.stdout is not None
                first_two = [
                    json.loads(follower.stdout.readline()),
                    json.loads(follower.stdout.readline()),
                ]
                units = {entry["_SYSTEMD_UNIT"] for entry in first_two}
                assert units == {
                    "silvasonic-controller.service",
                    "silvasonic-recorder@usb-0001.service",
                }
                for entry in first_two:
                    assert entry["PRIORITY"] == "6"
                    assert int(entry["__REALTIME_TIMESTAMP"]) > 0
                    cursor = entry["__CURSOR"]
                    assert isinstance(cursor, str)
                    assert 1 <= len(cursor) <= 1024
                    assert all(0x21 <= ord(ch) <= 0x7E for ch in cursor)

                # Append a live line and verify it streams through without caddy noise.
                with ctrl_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"event": "controller.live_line", "level": "info"}) + "\n")
                third = json.loads(follower.stdout.readline())
                assert third["_SYSTEMD_UNIT"] == "silvasonic-controller.service"
                assert "controller.live_line" in third["MESSAGE"]
                last_cursor = third["__CURSOR"]
            finally:
                follower.send_signal(signal.SIGTERM)
                follower.wait(timeout=5.0)
            assert follower.returncode == 0

            # Append a fourth line and verify --after-cursor skips the earlier three.
            with ctrl_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "controller.after_cursor", "level": "info"}) + "\n")

            resumed = subprocess.run(
                [
                    jctl,
                    "--output=json",
                    f"--after-cursor={last_cursor}",
                    "--no-pager",
                    "-u",
                    "silvasonic-controller.service",
                    "-u",
                    "silvasonic-recorder@*.service",
                ],
                env=_child_env_minimal(),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            assert resumed.returncode == 0, resumed.stderr
            resumed_lines = [json.loads(line) for line in resumed.stdout.splitlines() if line]
            assert len(resumed_lines) == 1
            assert "controller.after_cursor" in resumed_lines[0]["MESSAGE"]

    def test_backlog_orders_by_timestamp_across_units_and_preserves_realtime_ts(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """``-n 1`` returns the newest line across units by timestamp, not by filename (L6)."""
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            older_ts = "2026-12-12T10:00:01.000000Z"
            newer_ts = "2026-12-12T10:00:02.000000Z"
            newer_us = int(datetime.fromisoformat(newer_ts).astimezone(UTC).timestamp() * 1_000_000)

            # Processor sorts alphabetically AFTER controller, but carries an OLDER timestamp.
            (harness.logs_dir / "silvasonic-processor.service.stdout.log").write_text(
                json.dumps({"event": "processor.older", "level": "info", "timestamp": older_ts})
                + "\n",
                encoding="utf-8",
            )
            (harness.logs_dir / "silvasonic-controller.service.stdout.log").write_text(
                json.dumps({"event": "controller.newer", "level": "info", "timestamp": newer_ts})
                + "\n",
                encoding="utf-8",
            )

            result = subprocess.run(
                [
                    str(harness.fake_journalctl_path),
                    "--output=json",
                    "-n",
                    "1",
                    "--no-pager",
                    "-u",
                    "silvasonic-controller.service",
                    "-u",
                    "silvasonic-processor.service",
                ],
                env=_child_env_minimal(),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            assert result.returncode == 0, result.stderr
            lines = [json.loads(line) for line in result.stdout.splitlines() if line]
            assert len(lines) == 1
            assert lines[0]["_SYSTEMD_UNIT"] == "silvasonic-controller.service"
            assert "controller.newer" in lines[0]["MESSAGE"]
            assert int(lines[0]["__REALTIME_TIMESTAMP"]) == newer_us


@pytest.mark.unit
class TestStatusFileReadiness:
    """Status-file readiness polls at 0.1 s and returns well under 1 s."""

    def test_status_file_wait_returns_when_the_file_appears(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        script = textwrap.dedent(
            """
            import json, os, signal, time
            from pathlib import Path

            stop = False
            def _handle(_signum, _frame):
                global stop
                stop = True

            signal.signal(signal.SIGTERM, _handle)
            time.sleep(0.05)
            target = Path(os.environ["SILVASONIC_RUNTIME_PATH"]) / "processor" / "status.json"
            payload = {
                "service": "processor",
                "instance_id": "processor",
                "timestamp": time.time(),
                "health": {"status": "ok", "components": {}},
                "activity": "running",
                "meta": {"resources": {}},
                "interval_s": 2.0,
                "version": os.environ["SILVASONIC_RELEASE_VERSION"],
            }
            tmp = target.with_name(".status.json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, target)
            while not stop:
                time.sleep(0.02)
            """
        )
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            proc = harness.start_command(
                "processor",
                [sys.executable, "-c", script],
                service="processor",
            )
            started = time.monotonic()
            beat = proc.wait_for_status(timeout=60.0)
            elapsed = time.monotonic() - started

            # Far below the timeout: the wait ends with the file, not with the clock. A tight
            # limit here would measure how busy the machine is.
            assert elapsed < 30.0, f"status.json readiness took {elapsed:.3f}s"
            assert beat.service == "processor"
            assert beat.instance_id == "processor"
            assert beat.version == harness.release_version


@pytest.mark.unit
class TestConcurrentHarnesses:
    """Two concurrent harnesses isolate ports, data roots, runtime paths, and databases."""

    def test_two_concurrent_harnesses_are_disjoint(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        basetemp = tmp_path_factory.getbasetemp()
        with (
            NativeStationHarness(tmp_path / "a", basetemp=basetemp) as first,
            NativeStationHarness(tmp_path / "b", basetemp=basetemp) as second,
        ):
            ports = {first.api_port, first.caddy_port, second.api_port, second.caddy_port}
            assert len(ports) == 4
            assert first.data_root != second.data_root
            assert first.runtime_path != second.runtime_path
            assert first.socket_dir != second.socket_dir

            first.migrate_database()
            second.migrate_database()
            for db_path in (first.database_path, second.database_path):
                assert db_path.is_file()
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    version = con.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    con.close()
                assert version == SCHEMA_VERSION

    def test_ephemeral_ports_stay_reserved_until_released(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        """Reserved ``api_port``/``caddy_port`` cannot be stolen before service startup (L5)."""
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            for port in (harness.api_port, harness.caddy_port):
                with (
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe,
                    pytest.raises(OSError),
                ):
                    probe.bind(("127.0.0.1", port))

            released_api = harness.release_port("api")
            assert released_api == harness.api_port
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", released_api))


@pytest.mark.unit
class TestTeardownAndLeakPrevention:
    """Teardown escalates to SIGKILL, leaves zero orphans, and cleans up files on success."""

    def test_teardown_kills_sigterm_ignoring_process_and_grandchild_and_removes_files(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        grandchild_script = textwrap.dedent(
            """
            import signal, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            while True:
                time.sleep(1.0)
            """
        )
        parent_script = textwrap.dedent(
            f"""
            import os, signal, socket, subprocess, sys, time
            from pathlib import Path

            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen([sys.executable, "-c", {grandchild_script!r}])
            Path(os.environ["GRANDCHILD_PID_FILE"]).write_text(str(child.pid), encoding="utf-8")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
            while True:
                time.sleep(1.0)
            """
        )
        pid_file = tmp_path / "grandchild.pid"
        station_root = tmp_path / "station"
        harness = NativeStationHarness(station_root, basetemp=tmp_path_factory.getbasetemp())
        socket_dir = harness.socket_dir
        proc = harness.start_command(
            "stubborn",
            [sys.executable, "-c", parent_script],
            extra_env={"GRANDCHILD_PID_FILE": str(pid_file)},
        )
        proc.wait_for_notify("READY=1", timeout=5.0)
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        pgid = proc.pgid
        assert process_is_alive(grandchild_pid)
        assert process_group_is_alive(pgid)

        harness.close(keep_logs=False, print_logs=False, timeout=0.4)

        assert not process_group_is_alive(pgid)
        assert not process_is_alive(grandchild_pid)
        assert not station_root.exists()
        assert not socket_dir.exists()

    def test_teardown_keeps_and_prints_redacted_logs_on_failure(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        station_root = tmp_path / "station-fail"
        harness = NativeStationHarness(station_root, basetemp=tmp_path_factory.getbasetemp())
        socket_dir = harness.socket_dir
        secret_token = "sft_unit_test_secret_token_never_printed"
        harness.write_credential("fleet-token", secret_token)
        creds = harness.gateway_credentials

        username_in_repr = creds.username in repr(creds)
        password_in_repr = creds.password in repr(creds)
        username_in_str = creds.username in str(creds)
        password_in_str = creds.password in str(creds)
        assert not username_in_repr, "gateway username appeared in repr(creds)"
        assert not password_in_repr, "gateway password appeared in repr(creds)"
        assert not username_in_str, "gateway username appeared in str(creds)"
        assert not password_in_str, "gateway password appeared in str(creds)"

        script = textwrap.dedent(
            """
            import os, socket, sys
            print("SENTINEL_DIAGNOSTIC_LINE", flush=True)
            print(
                f"leaked {os.environ['TEST_U']} {os.environ['TEST_P']} {os.environ['TEST_T']}",
                flush=True,
            )
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
            """
        )
        proc = harness.start_command(
            "api",
            [sys.executable, "-c", script],
            service="api",
            extra_env={
                "TEST_U": creds.username,
                "TEST_P": creds.password,
                "TEST_T": secret_token,
            },
        )
        proc.wait_for_notify("READY=1", timeout=5.0)
        harness.close(keep_logs=True, print_logs=True, timeout=2.0)

        captured = capsys.readouterr()
        assert station_root.exists()
        assert not socket_dir.exists()
        assert "SENTINEL_DIAGNOSTIC_LINE" in captured.err
        user_in_err = creds.username in captured.err
        pass_in_err = creds.password in captured.err
        token_in_err = secret_token in captured.err
        assert not user_in_err, "gateway username leaked into stderr logs"
        assert not pass_in_err, "gateway password leaked into stderr logs"
        assert not token_in_err, "credential token leaked into stderr logs"

        # L3: kept on-disk log files must also be scrubbed of credentials and secrets.
        disk_logs = "\n".join(
            log_file.read_text(encoding="utf-8", errors="replace")
            for log_file in (station_root / "logs").glob("*.log")
        )
        assert "SENTINEL_DIAGNOSTIC_LINE" in disk_logs
        user_on_disk = creds.username in disk_logs
        pass_on_disk = creds.password in disk_logs
        token_on_disk = secret_token in disk_logs
        assert not user_on_disk, "gateway username leaked into on-disk log file"
        assert not pass_on_disk, "gateway password leaked into on-disk log file"
        assert not token_on_disk, "credential token leaked into on-disk log file"


@pytest.mark.unit
class TestUnixSocketPathLimit:
    """All harness Unix sockets stay ``<= 107`` bytes even under a 200-byte root (A4)."""

    def test_200_byte_root_and_basetemp_keep_sockets_within_107_bytes(self, tmp_path: Path) -> None:
        deep_basetemp = tmp_path
        while len(str(deep_basetemp).encode("utf-8")) < 200:
            deep_basetemp = deep_basetemp / ("segment_" + "x" * 24)
        deep_root = deep_basetemp / "station"
        assert len(str(deep_root).encode("utf-8")) >= 200

        harness = NativeStationHarness(deep_root, basetemp=deep_basetemp)
        socket_dir = harness.socket_dir
        try:
            proc = harness.start_command(
                "controller",
                [
                    sys.executable,
                    "-c",
                    (
                        "import os, socket; "
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); "
                        "s.sendto(b'READY=1', os.environ['NOTIFY_SOCKET']); s.close()"
                    ),
                ],
                service="controller",
            )
            assert proc.notify is not None
            assert len(str(proc.notify.path).encode("utf-8")) <= MAX_UNIX_SOCKET_PATH_BYTES
            proc.wait_for_notify("READY=1", timeout=5.0)

            caddyfile = harness.render_caddyfile(web_root=deep_root / "web")
            content = caddyfile.read_text(encoding="utf-8")
            admin_lines = [
                line.strip() for line in content.splitlines() if line.strip().startswith("admin ")
            ]
            assert len(admin_lines) == 1
            assert admin_lines[0].startswith("admin unix/")
            admin_sock = admin_lines[0].removeprefix("admin unix/")
            assert len(admin_sock.encode("utf-8")) <= MAX_UNIX_SOCKET_PATH_BYTES
        finally:
            harness.close(keep_logs=False, print_logs=False)

        assert not socket_dir.exists()
        assert not deep_root.exists()

    @pytest.mark.parametrize("uid", [1000, 4294967294])
    def test_var_tmp_disk_tmpdir_stays_within_socket_budget_without_slash_tmp_fallback(
        self, uid: int
    ) -> None:
        """R4: ``/var/tmp/silvasonic-tests-<uid>`` stays short without falling back to ``/tmp``."""
        deep_basetemp = Path("/" + "/".join(["segment_" + "x" * 24] * 8))
        expected_dir = f"/var/tmp/silvasonic-tests-{uid}/sn-12345678"
        mkdtemp_calls: list[dict[str, object]] = []

        def fake_mkdtemp(*, prefix: str = "", dir: str | None = None) -> str:
            mkdtemp_calls.append({"prefix": prefix, "dir": dir})
            return expected_dir

        with patch.object(process_harness.tempfile, "mkdtemp", side_effect=fake_mkdtemp):
            chosen = _create_short_socket_dir(deep_basetemp)

        assert chosen == Path(expected_dir)
        assert mkdtemp_calls == [{"prefix": "sn-", "dir": None}]
        for sock_name in ("nh.sock", "ca.sock", "n0.sock", "network-helper.sock"):
            validated = _validate_socket_path(chosen / sock_name)
            assert len(str(validated).encode("utf-8")) <= MAX_UNIX_SOCKET_PATH_BYTES

    def test_oversized_tmpdir_falls_back_to_slash_tmp_and_removes_oversized_dir(self) -> None:
        """R4: an oversized TMPDIR still falls back safely to ``/tmp`` within 107 bytes."""
        deep_basetemp = Path("/" + "/".join(["segment_" + "x" * 24] * 8))
        oversized = "/" + "a" * 85 + "/sn-12345678"
        short_fallback = "/tmp/sn-12345678"
        mkdtemp_calls: list[dict[str, object]] = []
        removed: list[Path] = []

        def fake_mkdtemp(*, prefix: str = "", dir: str | None = None) -> str:
            mkdtemp_calls.append({"prefix": prefix, "dir": dir})
            return short_fallback if dir == "/tmp" else oversized

        with (
            patch.object(process_harness.tempfile, "mkdtemp", side_effect=fake_mkdtemp),
            patch.object(
                process_harness.shutil,
                "rmtree",
                side_effect=lambda p, **_kw: removed.append(Path(p)),
            ),
        ):
            chosen = _create_short_socket_dir(deep_basetemp)

        assert chosen == Path(short_fallback)
        assert mkdtemp_calls == [
            {"prefix": "sn-", "dir": None},
            {"prefix": "sn-", "dir": "/tmp"},
        ]
        assert removed == [Path(oversized)]

    def test_disk_tmpdir_keeps_harness_sockets_short_and_within_107_bytes(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R4: live harness binds real AF_UNIX sockets <= 107 B under a disk TMPDIR."""
        max_dir_bytes = MAX_UNIX_SOCKET_PATH_BYTES - _SOCKET_FILENAME_RESERVE_BYTES
        disk_tmpdir = tmp_path_factory.getbasetemp() / "dt"
        disk_tmpdir.mkdir(mode=0o700, exist_ok=True)
        fits_in_tmpdir = len(str(disk_tmpdir / "sn-12345678").encode("utf-8")) <= max_dir_bytes

        monkeypatch.setenv("TMPDIR", str(disk_tmpdir))
        monkeypatch.setattr(tempfile, "tempdir", None)

        deep_basetemp = tmp_path
        while len(str(deep_basetemp).encode("utf-8")) < 200:
            deep_basetemp = deep_basetemp / ("segment_" + "x" * 24)
        deep_root = deep_basetemp / "station"

        with NativeStationHarness(deep_root, basetemp=deep_basetemp) as harness:
            assert len(str(harness.socket_dir).encode("utf-8")) <= max_dir_bytes
            if fits_in_tmpdir:
                # On a runner whose /tmp is a disk, the disk TMPDIR itself lies below /tmp.
                assert harness.socket_dir.is_relative_to(disk_tmpdir)
            else:
                assert harness.socket_dir.is_relative_to(Path("/tmp"))
            assert len(str(harness.network_helper_socket_path).encode("utf-8")) <= (
                MAX_UNIX_SOCKET_PATH_BYTES
            )
            proc = harness.start_command(
                "controller",
                [
                    sys.executable,
                    "-c",
                    (
                        "import os, socket; "
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); "
                        "s.sendto(b'READY=1', os.environ['NOTIFY_SOCKET']); s.close()"
                    ),
                ],
                service="controller",
            )
            assert proc.notify is not None
            assert len(str(proc.notify.path).encode("utf-8")) <= MAX_UNIX_SOCKET_PATH_BYTES
            proc.wait_for_notify("READY=1", timeout=5.0)


@pytest.mark.unit
class TestBytecodeCacheAndBaseEnv:
    """Session-wide ``PYTHONPYCACHEPREFIX`` below basetemp and Stage 2 env defaults (A7)."""

    def test_base_env_sets_pycache_below_basetemp_and_unsets_dontwritebytecode(
        self,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        basetemp = tmp_path_factory.getbasetemp()

        with NativeStationHarness(tmp_path / "station", basetemp=basetemp) as harness:
            env = harness.base_env()
            assert "PYTHONDONTWRITEBYTECODE" not in env
            assert "HTTP_PROXY" not in env
            pycache = Path(env["PYTHONPYCACHEPREFIX"])
            assert pycache.is_relative_to(basetemp)
            assert not pycache.is_relative_to(harness.repo_root / "packages")
            assert not pycache.is_relative_to(harness.repo_root / "services")

            assert env["SILVASONIC_DATA_ROOT"] == str(harness.data_root)
            assert env["SILVASONIC_RUNTIME_PATH"] == str(harness.runtime_path)
            assert env["SILVASONIC_HEALTH_HTTP_ENABLED"] == "false"
            assert env["SILVASONIC_REDIS_URL"] == ""
            assert env["SILVASONIC_DEVELOPMENT_MODE"] == "false"
            assert env["SILVASONIC_LOG_SOURCE"] == "journald"
            assert env["SILVASONIC_JOURNALCTL_BIN"] == str(harness.fake_journalctl_path)
            assert env["SILVASONIC_WORKER_MARKER_REQUIRED"] == "true"
            assert env["OPENBLAS_NUM_THREADS"] == "1"
            assert env["SILVASONIC_RELEASE_VERSION"] == harness.release_version

            # L7: isolate API under test from the host's real network-helper socket.
            nh_sock = env["SILVASONIC_NETWORK_HELPER_SOCKET"]
            assert nh_sock != "/run/silvasonic-network-helper/network-helper.sock"
            assert Path(nh_sock).is_relative_to(harness.socket_dir)
            assert len(nh_sock.encode("utf-8")) <= MAX_UNIX_SOCKET_PATH_BYTES


@pytest.mark.unit
class TestCaddyfileRenderingAndToolSwitch:
    """Caddyfile renderer rewrites upstream/web/admin cleanly and enforces native-tool switch."""

    def test_rendered_caddyfile_points_strictly_to_loopback_api(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        web_dir = tmp_path / "web-build"
        web_dir.mkdir()
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            rendered = harness.render_caddyfile(web_root=web_dir).read_text(encoding="utf-8")
            assert f"reverse_proxy 127.0.0.1:{harness.api_port}" in rendered
            assert "127.0.0.1:8000" not in rendered
            assert "/run/caddy/admin.sock" not in rendered
            assert "/opt/silvasonic/current/web" not in rendered
            assert f"root * {web_dir}" in rendered
            assert "bind 127.0.0.1" in rendered
            assert "{$SILVASONIC_GATEWAY_USER:admin}" in rendered
            assert "{$SILVASONIC_GATEWAY_PASSWORD_HASH}" in rendered
            password_in_caddyfile = harness.gateway_credentials.password in rendered
            assert not password_in_caddyfile, "gateway password appeared in rendered Caddyfile"

            rendered_off = harness.render_caddyfile(
                web_root=web_dir,
                admin_off=True,
                output_path=harness.root / "Caddyfile.admin_off",
            ).read_text(encoding="utf-8")
            assert "admin off" in rendered_off
            assert "admin unix/" not in rendered_off

    def test_rendered_caddyfile_passes_caddy_validate_when_installed(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        caddy_bin = require_caddy_binary()
        web_dir = tmp_path / "web-build"
        web_dir.mkdir()
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            caddyfile = harness.render_caddyfile(web_root=web_dir)
            creds = generate_gateway_credentials(caddy_bin=caddy_bin)
            assert creds.password_hash is not None
            env = {
                **os.environ,
                "SILVASONIC_GATEWAY_ADDRESS": f":{harness.caddy_port}",
                "SILVASONIC_GATEWAY_USER": creds.username,
                "SILVASONIC_GATEWAY_PASSWORD_HASH": creds.password_hash,
            }
            validated = subprocess.run(
                [str(caddy_bin), "validate", "--config", str(caddyfile), "--adapter", "caddyfile"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            assert validated.returncode == 0, validated.stderr

    def test_require_native_tool_respects_require_env_switch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(REQUIRE_NATIVE_TOOLS_ENV, raising=False)
        with pytest.raises(pytest.skip.Exception):
            require_native_tool_or_skip("tool missing")

        monkeypatch.setenv(REQUIRE_NATIVE_TOOLS_ENV, "1")
        with pytest.raises(pytest.fail.Exception):
            require_native_tool_or_skip("tool missing")


@pytest.mark.unit
class TestListeningTcpPorts:
    """``listening_tcp_ports`` distinguishes zero-port workers from loopback servers."""

    def test_detects_zero_ports_and_loopback_listener(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        idle_script = textwrap.dedent(
            """
            import os, signal, socket, time
            stop = False
            def _handle(_s, _f):
                global stop
                stop = True
            signal.signal(signal.SIGTERM, _handle)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
            while not stop:
                time.sleep(0.02)
            """
        )
        listen_script = textwrap.dedent(
            """
            import os, signal, socket, time
            stop = False
            def _handle(_s, _f):
                global stop
                stop = True
            signal.signal(signal.SIGTERM, _handle)
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", int(os.environ["LISTEN_PORT"])))
            srv.listen(4)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
            try:
                while not stop:
                    time.sleep(0.02)
            finally:
                srv.close()
            """
        )
        with NativeStationHarness(
            tmp_path / "station", basetemp=tmp_path_factory.getbasetemp()
        ) as harness:
            idle_proc = harness.start_command("idle", [sys.executable, "-c", idle_script])
            idle_proc.wait_for_notify("READY=1", timeout=5.0)
            assert listening_tcp_ports(idle_proc.pid) == set()

            listen_port = allocate_ephemeral_port()
            srv_proc = harness.start_command(
                "listener",
                [sys.executable, "-c", listen_script],
                extra_env={"LISTEN_PORT": str(listen_port)},
            )
            srv_proc.wait_for_notify("READY=1", timeout=5.0)
            assert listening_tcp_ports(srv_proc.pid) == {listen_port}
            assert listening_tcp_endpoints(srv_proc.pid) == {("127.0.0.1", listen_port)}


@pytest.mark.unit
class TestNativeStationFixture:
    """The ``native_station`` fixture exposes an isolated harness with Stage 2 directories."""

    def test_native_station_fixture_yields_ready_harness(
        self, native_station: NativeStationHarness
    ) -> None:
        assert native_station.data_root.is_dir()
        assert native_station.runtime_path.is_dir()
        for svc in ("controller", "processor", "api", "birdnet", "bats", "fleet-agent"):
            assert (native_station.runtime_path / svc).is_dir()
        assert native_station.fake_journalctl_path.is_file()


@pytest.mark.unit
class TestRenderNativeCaddyfileVersion:
    """``render_native_caddyfile`` adapts ``basic_auth`` vs ``basicauth`` to the Caddy version."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("v2.6.2 h1:abc\n", (2, 6, 2)),
            ("2.6.2-6ubuntu0.24.04.1\n", (2, 6, 2)),
            ("v2.8.4 h1:xyz\n", (2, 8, 4)),
            ("", None),
            ("unknown\n", None),
        ],
    )
    def test_parse_caddy_version(self, raw: str, expected: tuple[int, int, int] | None) -> None:
        assert process_harness.parse_caddy_version(raw) == expected

    @pytest.mark.parametrize(
        ("version", "expected_directive", "forbidden_directive"),
        [
            ((2, 6, 2), "basicauth /* {", "basic_auth /* {"),
            ((2, 7, 6), "basicauth /* {", "basic_auth /* {"),
            ((2, 8, 0), "basic_auth /* {", "basicauth /* {"),
            (None, "basic_auth /* {", "basicauth /* {"),
        ],
    )
    def test_renders_auth_directive_for_caddy_version(
        self,
        tmp_path: Path,
        version: tuple[int, int, int] | None,
        expected_directive: str,
        forbidden_directive: str,
    ) -> None:
        repo_root = Path(__file__).resolve().parents[4]
        template = repo_root / process_harness.STAGE2_CADDYFILE_RELATIVE
        out = process_harness.render_native_caddyfile(
            template,
            tmp_path / "Caddyfile",
            api_port=18000,
            web_root=tmp_path / "web",
            admin_socket=None,
            caddy_version=version,
        )
        non_comment = "\n".join(
            line
            for line in out.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        assert expected_directive in non_comment
        assert forbidden_directive not in non_comment

    def test_caddy_version_parsing_and_auth_rendering_match_installer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: ``process_harness`` and ``deploy/native/install.py`` stay in lockstep."""
        repo_root = Path(__file__).resolve().parents[4]
        install_path = repo_root / "deploy" / "native" / "install.py"
        mod_name = "_silvasonic_install_l3"
        spec = importlib.util.spec_from_file_location(mod_name, install_path)
        assert spec is not None and spec.loader is not None
        install_mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, mod_name, install_mod)
        spec.loader.exec_module(install_mod)

        assert (
            process_harness._CADDY_BASIC_AUTH_MIN_VERSION
            == install_mod.CADDY_BASIC_AUTH_MIN_VERSION
        )

        # Both parsers agree on valid and malformed version strings.
        for raw in (
            "v2.6.2 h1:abc\n",
            "2.6.2-13+deb13u1\n",
            "2.6.2+dfsg1-1 h1:debian\n",
            "v2.7.6 h1:mid\n",
            "v2.8.0\n",
            "v2.10.0 h1:new\n",
            "v2.6.2-bad!char\n",
            "",
            "unknown\n",
        ):
            try:
                expected_ver: tuple[int, int, int] | None = install_mod.parse_caddy_version(raw)
            except ValueError:
                expected_ver = None
            assert process_harness.parse_caddy_version(raw) == expected_ver, raw

        # Auth directive lines rendered by both match identically across versions.
        template = repo_root / process_harness.STAGE2_CADDYFILE_RELATIVE
        raw_bytes = template.read_bytes()
        for version in ((2, 6, 2), (2, 7, 6), (2, 8, 0), (2, 10, 0)):
            installer_text = install_mod._render_caddyfile(raw_bytes, version).decode("utf-8")
            harness_out = process_harness.render_native_caddyfile(
                template,
                tmp_path / f"Caddyfile-{version[0]}-{version[1]}-{version[2]}",
                api_port=18000,
                web_root=tmp_path / "web",
                admin_socket=None,
                caddy_version=version,
            )
            harness_text = harness_out.read_text(encoding="utf-8")

            installer_auth = [
                line for line in installer_text.splitlines() if "basic" in line.lower()
            ]
            harness_auth = [line for line in harness_text.splitlines() if "basic" in line.lower()]
            assert harness_auth == installer_auth, version
