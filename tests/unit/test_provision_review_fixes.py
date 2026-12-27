"""Regression tests for review findings L1-L3, L5, and L6 (R18-R20, R22-R23)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings

from tests.unit.test_provision_enrol import (
    ADMIN_URL,
    _enrol_child_for,
    _write_child_for,
    _write_offline_medium,
)
from tests.unit.test_provision_write import (
    _asgi_transport,
    _disk_info_for_sparse,
    _make_sparse_disk,
    _setup_batch_and_cache,
    _sparse_disk_fingerprint,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture
def real_fleet_client(tmp_path: Path) -> Iterator[TestClient]:
    """Real ``central/fleet`` FastAPI admin app in-process on SQLite."""
    db_path = tmp_path / "fleet.db"
    settings = FleetServerSettings(
        DB_PATH=db_path,
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
    app = create_app(settings)
    with TestClient(app, base_url=ADMIN_URL, follow_redirects=False) as tc:
        yield tc


class TestPreDiskCtrlCR18:
    """R18 (L1): Ctrl-C before a disk is chosen reports an untouched medium for write & replace."""

    @pytest.mark.parametrize("where", ["bundle", "facts", "inspect"])
    @pytest.mark.parametrize("mode", ["write", "replace"])
    def test_r18_ctrl_c_before_disk_chosen_raises_pre_write_interrupt(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        where: str,
        mode: str,
    ) -> None:
        from _provision import bundle_cache, writer, writer_child

        if mode == "write":
            built, cache, batch, sec = _setup_batch_and_cache(
                tmp_path, station_names=("Early CtrlC",)
            )
            disk_path = _make_sparse_disk(tmp_path / "early.raw")
            disk = _disk_info_for_sparse(disk_path, serial="EARLY-1")
            st_name = "Early CtrlC"
        else:
            built, cache, batch, sec, old_path, _old_disk, _w_res = _write_offline_medium(
                tmp_path,
                station_names=("Early CtrlC",),
                station_name="Early CtrlC",
                serial="OLD-EARLY-1",
                disk_name="old_early.raw",
            )
            old_path.unlink(missing_ok=True)
            disk_path = _make_sparse_disk(tmp_path / "early.raw")
            disk = _disk_info_for_sparse(disk_path, serial="EARLY-2")
            st_name = "Early CtrlC"

        if where == "bundle":
            monkeypatch.setattr(
                bundle_cache,
                "prepare_bundle_and_models",
                lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c bundle")),
            )

        def _facts() -> list[Any]:
            if where == "facts":
                raise KeyboardInterrupt("ctrl-c facts")
            return [disk]

        def _inspect(_path: Path, **_k: Any) -> Any:
            raise KeyboardInterrupt("ctrl-c inspect")

        kwargs: dict[str, Any] = {
            "device": disk_path,
            "keyring_path": built.keyring_path,
            "cache_dir": cache,
            "secret_command": [str(sec)],
            "facts_reader": _facts,
            "confirm_fn": lambda _p: "y",
            "child_runner": _write_child_for(disk),
            "_allow_sparse_file_for_tests": True,
        }
        if where == "inspect":
            kwargs["inspector_runner"] = _inspect

        with pytest.raises(KeyboardInterrupt) as exc_info:
            if mode == "write":
                writer.write_station(batch, **kwargs)
            else:
                writer.replace_station(batch, station_name=st_name, **kwargs)
        assert isinstance(exc_info.value, writer_child.PreWriteInterruptError), (
            f"expected PreWriteInterruptError, got {type(exc_info.value).__name__}"
        )

        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("mode", ["write", "replace"])
    def test_r18_cli_ctrl_c_while_waiting_for_disk_says_untouched(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        mode: str,
    ) -> None:
        import provision as provision_cli
        from _provision import writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Early CLI",))

        def _kbd() -> list[Any]:
            raise KeyboardInterrupt

        if mode == "write":
            orig = writer.write_station

            def _wrapped(*a: Any, **k: Any) -> Any:
                k["facts_reader"] = _kbd
                return orig(*a, **k)

            monkeypatch.setattr(writer, "write_station", _wrapped)
            argv = [
                "write",
                str(batch),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache),
                "--secret-cmd",
                str(sec),
            ]
        else:
            orig_r = writer.replace_station

            def _wrapped_r(*a: Any, **k: Any) -> Any:
                k["facts_reader"] = _kbd
                return orig_r(*a, **k)

            monkeypatch.setattr(writer, "replace_station", _wrapped_r)
            argv = [
                "replace",
                str(batch),
                "--station",
                "Early CLI",
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache),
                "--secret-cmd",
                str(sec),
            ]

        rc = provision_cli.main(argv)
        err = capsys.readouterr().err
        assert rc == 130
        assert "untouched" in err.lower(), err
        assert "incomplete" not in err.lower(), err


class TestChildNeverStartedRefusalR19:
    """R19 (L2): a root child that never started is a pre-write refusal."""

    @pytest.mark.parametrize(
        "exc_factory",
        [
            lambda: FileNotFoundError(2, "No such file or directory", "sudo"),
            lambda: OSError(12, "Cannot allocate memory"),
            lambda: ValueError("embedded null byte in argument"),
        ],
        ids=["sudo_missing", "popen_oserror", "bad_argument"],
    )
    def test_r19_write_child_popen_failure_revokes_token_and_not_interrupted(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        exc_factory: Any,
    ) -> None:
        from _provision import disks, ledger, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("No Sudo",))
        p = _make_sparse_disk(tmp_path / "nosudo.raw")
        d = _disk_info_for_sparse(p, serial="CARD-NOSUDO")
        before = _sparse_disk_fingerprint(p)
        tr = _asgi_transport(real_fleet_client)

        orig_popen = subprocess.Popen

        def _failing_popen(cmd: Any, *a: Any, **k: Any) -> Any:
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "sudo":
                raise exc_factory()
            return orig_popen(cmd, *a, **k)

        monkeypatch.setattr(subprocess, "Popen", _failing_popen)
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.rule == disks.RULE_PRE_WRITE
        assert _sparse_disk_fingerprint(p) == before
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert live == [], f"token stayed live after child failed to start: {live}"
        res = ledger.reserve_station_for_write(
            ledger.ledger_path_for_batch(batch),
            batch_id="bench-2027",
            candidates=[("No Sudo", "silvasonic-no-sudo")],
            station_name="No Sudo",
        )
        assert res is not None
        assert res.prior_medium_serials == (), "untouched medium counted as interrupted write"
        ledger.release_station_reservation(ledger.ledger_path_for_batch(batch), "No Sudo")
        p.unlink(missing_ok=True)

    def test_r19_write_and_replace_injected_child_runner_start_error_revokes_and_refuses(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        from _provision import disks, ledger, writer

        tr = _asgi_transport(real_fleet_client)

        def _no_sudo(_plan: Path, **_k: Any) -> Any:
            raise FileNotFoundError(2, "No such file or directory", "sudo")

        # 1. write
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path / "w", station_names=("W One",))
        p = _make_sparse_disk(tmp_path / "w" / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-W1")
        with pytest.raises(disks.DiskRefusalError) as exc_w:
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                child_runner=_no_sudo,
                _allow_sparse_file_for_tests=True,
            )
        assert exc_w.value.rule == disks.RULE_PRE_WRITE
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        res_w = ledger.reserve_station_for_write(
            ledger.ledger_path_for_batch(batch),
            batch_id="bench-2027",
            candidates=[("W One", "silvasonic-w-one")],
            station_name="W One",
        )
        assert res_w is not None and res_w.prior_medium_serials == ()
        ledger.release_station_reservation(ledger.ledger_path_for_batch(batch), "W One")
        p.unlink(missing_ok=True)

        # 2. replace (old token stays valid, newly minted token revoked, not counted as interrupted)
        built2, cache2, batch2, sec2, old_p, _old_d, w_res = _write_offline_medium(
            tmp_path / "r",
            station_names=("R One",),
            station_name="R One",
            serial="CARD-OLD",
            disk_name="old.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        old_p.unlink(missing_ok=True)
        new_p = _make_sparse_disk(tmp_path / "r" / "new.raw")
        new_d = _disk_info_for_sparse(new_p, serial="CARD-NEW-FAIL")
        with pytest.raises(disks.DiskRefusalError) as exc_r:
            writer.replace_station(
                batch2,
                station_name="R One",
                device=new_p,
                keyring_path=built2.keyring_path,
                cache_dir=cache2,
                secret_command=[str(sec2)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [new_d],
                confirm_fn=lambda _p: "y",
                child_runner=_no_sudo,
                _allow_sparse_file_for_tests=True,
            )
        assert exc_r.value.rule == disks.RULE_PRE_WRITE
        live_ids = [
            t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        ]
        assert live_ids == [w_res.token_id], f"only original token should remain live: {live_ids}"
        res_r = ledger.reserve_station_for_replace(
            ledger.ledger_path_for_batch(batch2),
            batch_id="bench-2027",
            candidates=[("R One", "silvasonic-r-one")],
            station_name="R One",
        )
        assert res_r.prior_medium_serials == ()
        ledger.release_station_reservation(ledger.ledger_path_for_batch(batch2), "R One")
        new_p.unlink(missing_ok=True)


class TestEnrolLostTokenAnswerR20:
    """R20 (L3): enrol handles a lost answer to POST /station-tokens."""

    def test_r20_enrol_lost_token_answer_lists_once_and_revokes_stray(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        from _provision import fleet_client, writer

        _b, _c, batch, _s, disk_path, d, _w = _write_offline_medium(tmp_path)
        real = _asgi_transport(real_fleet_client)
        methods: list[tuple[str, str]] = []

        def _lose_post_once(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            methods.append((m, u.split("/api/v1", 1)[-1]))
            r = real(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                raise fleet_client.FleetUnavailableError("connection reset after POST")
            return r

        with pytest.raises(fleet_client.FleetUnavailableError):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_lose_post_once,
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(d),
                _allow_sparse_file_for_tests=True,
            )

        # Stray token was discovered by listing once after POST and revoked.
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert live == [], f"stray token was not revoked: {live}"
        post_idx = next(i for i, (m, _) in enumerate(methods) if m == "POST")
        after_post = methods[post_idx + 1 :]
        assert [m for m, _ in after_post] == ["GET", "DELETE"], after_post
        disk_path.unlink(missing_ok=True)

    def test_r20_enrol_lost_token_answer_and_cleanup_fails_warns_and_records_like_write(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        from _provision import fleet_client, ledger, writer

        _b, _c, batch, _s, disk_path, d, _w = _write_offline_medium(tmp_path)
        real = _asgi_transport(real_fleet_client)
        post_seen = {"done": False}

        def _lose_post_and_after(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if post_seen["done"]:
                raise fleet_client.FleetUnavailableError("server still unreachable")
            r = real(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                post_seen["done"] = True
                raise fleet_client.FleetUnavailableError("timeout reading POST answer")
            return r

        msgs: list[str] = []
        with pytest.raises(fleet_client.FleetUnavailableError) as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_lose_post_and_after,
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(d),
                progress_fn=msgs.append,
                _allow_sparse_file_for_tests=True,
            )

        # Server still holds the 1 stray token, tool warned like write, and ledger recorded it.
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live) == 1
        last = ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1]
        assert last.token_status == "pending"
        assert last.token_may_exist_on_server is True
        assert last.token_pending_reason == "token_request_no_answer"
        said = "\n".join([*msgs, str(exc_info.value)])
        assert "token: pending" in said.lower()
        assert "may exist" in said.lower()
        assert "enrol" in said.lower()

        # Re-running enrol once the server is back cleans up the stray and leaves 1 token.
        res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d),
            _allow_sparse_file_for_tests=True,
        )
        live_after = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in live_after] == [res.token_id]
        disk_path.unlink(missing_ok=True)


class TestParentOnlySigintR22:
    """R22 (L5): parent-only SIGINT waits for child and judges by marker; no Timeout/Perm leak."""

    def test_r22_permission_error_on_terminate_and_late_marker_stays_interrupted(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from _provision import ledger, writer, writer_child

        marker = writer_child.CHILD_WRITE_STARTED_MARKER

        class _LateMarkerStderr:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)
                self._idx = 0
                self._interrupted = False

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> bytes:
                if self._idx == 1 and not self._interrupted:
                    self._interrupted = True
                    raise KeyboardInterrupt("SIGINT to parent only")
                if self._idx >= len(self._lines):
                    raise StopIteration
                line = self._lines[self._idx]
                self._idx += 1
                return line

        class _RootChildPopen:
            def __init__(self, *, timeout_once: bool = False) -> None:
                self.stdout = io.BytesIO(b"")
                self.stderr = _LateMarkerStderr(
                    [b"checking disk...\n", f"{marker}\n".encode(), b"writing boot-a...\n"]
                )
                self.returncode = 0
                self._alive = True
                self.waited = False
                self._timeout_once = timeout_once

            def __enter__(self) -> _RootChildPopen:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def poll(self) -> int | None:
                return None if self._alive else self.returncode

            def terminate(self) -> None:
                raise PermissionError(1, "Operation not permitted")

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None and self._timeout_once:
                    self._timeout_once = False
                    raise subprocess.TimeoutExpired(cmd=["sudo"], timeout=timeout)
                self._alive = False
                self.waited = True
                return self.returncode

        # 1. Direct run_sudo_writer_child check: waits for child, sees late marker -> plain KBI.
        dummy_plan = tmp_path / "plan.json"
        dummy_plan.write_text("{}", encoding="utf-8")
        fake_popen = _RootChildPopen(timeout_once=True)
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", lambda *_a, **_k: fake_popen)
            with pytest.raises(KeyboardInterrupt) as exc_info:
                writer.run_sudo_writer_child(dummy_plan)
        assert not isinstance(exc_info.value, writer_child.PreWriteInterruptError)
        assert fake_popen.waited

        # 2. Integrated with write_station: token NOT revoked and card NOT marked refused.
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Sigint Box",))
        p = _make_sparse_disk(tmp_path / "sigint.raw")
        d = _disk_info_for_sparse(p, serial="CARD-SIGINT-L5")
        tr = _asgi_transport(real_fleet_client)

        fake_popen2 = _RootChildPopen(timeout_once=True)
        orig_popen = subprocess.Popen

        def _intercept_sudo_popen(cmd: Any, *a: Any, **k: Any) -> Any:
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "sudo":
                return fake_popen2
            return orig_popen(cmd, *a, **k)

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", _intercept_sudo_popen)
            with pytest.raises(KeyboardInterrupt) as exc_w:
                writer.write_station(
                    batch,
                    device=p,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    _allow_sparse_file_for_tests=True,
                )
        assert not isinstance(exc_w.value, writer_child.PreWriteInterruptError)
        assert fake_popen2.waited
        # Token must still be live (child wrote the medium!) and attempt counts as interrupted.
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live) == 1
        res = ledger.reserve_station_for_write(
            ledger.ledger_path_for_batch(batch),
            batch_id="bench-2027",
            candidates=[("Sigint Box", "silvasonic-sigint-box")],
            station_name="Sigint Box",
        )
        assert res is not None and res.prior_medium_serials == ("CARD-SIGINT-L5",)
        ledger.release_station_reservation(ledger.ledger_path_for_batch(batch), "Sigint Box")
        p.unlink(missing_ok=True)

    def test_r22_timeout_expired_does_not_replace_interrupt_and_no_marker_is_pre_write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from _provision import writer, writer_child

        class _NoMarkerStderr:
            def __init__(self) -> None:
                self._interrupted = False

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> bytes:
                if not self._interrupted:
                    self._interrupted = True
                    raise KeyboardInterrupt("SIGINT")
                raise StopIteration

        class _TimeoutThenExitPopen:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"")
                self.stderr = _NoMarkerStderr()
                self.returncode = 130
                self._alive = True
                self._timeout_once = True

            def __enter__(self) -> _TimeoutThenExitPopen:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def poll(self) -> int | None:
                return None if self._alive else self.returncode

            def terminate(self) -> None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                if timeout is not None and self._timeout_once:
                    self._timeout_once = False
                    raise subprocess.TimeoutExpired(cmd=["sudo"], timeout=timeout)
                self._alive = False
                return self.returncode

        dummy_plan = tmp_path / "plan2.json"
        dummy_plan.write_text("{}", encoding="utf-8")
        fake = _TimeoutThenExitPopen()
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", lambda *_a, **_k: fake)
            with pytest.raises(writer_child.PreWriteInterruptError):
                writer.run_sudo_writer_child(dummy_plan)


class TestEnrolGlueAndRetiredMessageR23:
    """R23 (L6): real run_sudo_enrol_child -> --enrol-plan round-trip & pinned retired message."""

    def test_r23_run_sudo_enrol_child_through_enrol_plan_and_no_secrets_in_argv(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from _provision import disks, secrets, staging, writer, writer_child

        _b, _c, _batch, _s, p, d, w = _write_offline_medium(tmp_path)
        canary_token = "sft_CANARY_ENROL_ARGV_0123456789abcdef"
        redactor = secrets.SecretRedactor()
        redactor.register(canary_token)
        seen_cmds: list[list[str]] = []

        with staging.stage_fleet_credentials(
            fleet_url="https://fleet.example.invalid",
            fleet_token=canary_token,
            silvasonic_gid=450,
            redactor=redactor,
        ) as creds:
            plan = writer_child.EnrolPlan(
                device_path=str(p),
                expected_real_path=str(p.resolve()),
                expected_model=d.model,
                expected_serial=d.serial,
                expected_size_bytes=d.size_bytes,
                expected_st_rdev=d.st_rdev,
                expected_st_ino=d.st_ino,
                expected_station_id=w.station_id,
                fleet_env_path=str(creds.fleet_env_path),
                fleet_token_path=str(creds.fleet_token_path),
                expected_silvasonic_gid=450,
                explicit_device=True,
                check_inspected_contents=False,
            )
            plan_path = creds.root_dir / "enrol-plan.json"
            writer_child.save_enrol_plan(plan, plan_path)

            # 1. Real child CLI refuses a regular file and parent parses refusal.
            def _real_child_cli(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
                seen_cmds.append(list(cmd))
                capsys.readouterr()
                rc = writer_child.main(cmd[3:])
                io_cap = capsys.readouterr()
                return subprocess.CompletedProcess(
                    cmd, rc, io_cap.out.encode("utf-8"), io_cap.err.encode("utf-8")
                )

            with pytest.raises(disks.DiskRefusalError) as exc_info:
                writer.run_sudo_enrol_child(plan_path, redactor=redactor, runner=_real_child_cli)
            assert exc_info.value.rule == disks.RULE_NODE_TYPE

            # 2. Success round-trip through --enrol-plan -> EnrolResult.to_dict -> EnrolResult.
            def _real_child_ok(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
                seen_cmds.append(list(cmd))
                assert cmd[3] == "--enrol-plan"
                res = writer_child.execute_enrol_plan(
                    writer_child.load_enrol_plan(Path(cmd[4])),
                    facts_reader=lambda: [d],
                    _allow_sparse_file_for_tests=True,
                )
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps(res.to_dict()).encode("utf-8"), b""
                )

            parsed = writer.run_sudo_enrol_child(
                plan_path, redactor=redactor, runner=_real_child_ok
            )

        assert len(seen_cmds) == 2
        for cmd in seen_cmds:
            assert cmd[0] == "sudo"
            assert cmd[1] == sys.executable
            assert cmd[2] == str(writer.WRITER_CHILD_SCRIPT)
            assert cmd[3] == "--enrol-plan"
            assert len(cmd) == 5
            assert all(canary_token not in arg for arg in cmd)
        assert parsed.gpt_guid == w.gpt_guid
        assert parsed.silvasonic_gid == 450
        assert parsed.total_seconds >= 0.0
        p.unlink(missing_ok=True)

    def test_r23_retired_station_enrol_refusal_has_dedicated_message(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        from _provision import ledger, writer

        _b, _c, batch, _s, disk_path, d, w = _write_offline_medium(tmp_path)
        lp = ledger.ledger_path_for_batch(batch)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="retired",
                batch_id=w.batch_id,
                station_id=w.station_id,
                name="Offline One",
                host=w.host,
            ),
        )
        with pytest.raises(ledger.LedgerError, match=r"is retired and cannot be enrolled"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: pytest.fail("must not prompt for retired station"),
                enrol_child_runner=_enrol_child_for(d),
                _allow_sparse_file_for_tests=True,
            )
        disk_path.unlink(missing_ok=True)


class TestReview1FindingsM1AndL6:
    """Review 1 findings M1 (repeated SIGINT drain) and L6 (preserve working token on lost POST)."""

    def test_m1_second_ctrl_c_in_fake_popen_keeps_draining_until_late_marker(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from _provision import writer, writer_child

        marker = writer_child.CHILD_WRITE_STARTED_MARKER

        class _TwoInterruptStderr:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)
                self._idx = 0
                self._interrupts_left = 2

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> bytes:
                if self._idx == 1 and self._interrupts_left > 0:
                    self._interrupts_left -= 1
                    raise KeyboardInterrupt("repeated SIGINT to parent")
                if self._idx >= len(self._lines):
                    raise StopIteration
                line = self._lines[self._idx]
                self._idx += 1
                return line

        class _UnstoppableChildPopen:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"")
                self.stderr = _TwoInterruptStderr(
                    [b"checking...\n", f"{marker}\n".encode(), b"writing slot a...\n"]
                )
                self.returncode = 0
                self._alive = True

            def __enter__(self) -> _UnstoppableChildPopen:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def poll(self) -> int | None:
                return None if self._alive else self.returncode

            def terminate(self) -> None:
                raise PermissionError(1, "Operation not permitted")

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self._alive = False
                return self.returncode

        dummy_plan = tmp_path / "m1_plan.json"
        dummy_plan.write_text("{}", encoding="utf-8")
        msgs: list[str] = []
        fake = _UnstoppableChildPopen()
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", lambda *_a, **_k: fake)
            with pytest.raises(KeyboardInterrupt) as exc_info:
                writer.run_sudo_writer_child(dummy_plan, progress_fn=msgs.append)
        assert not isinstance(exc_info.value, writer_child.PreWriteInterruptError), (
            "second Ctrl-C caused PreWriteInterruptError despite late CHILD_WRITE_STARTED_MARKER"
        )
        assert any("waiting" in m.lower() for m in msgs), msgs

    def test_m1_real_process_two_sigints_never_reports_untouched(self, tmp_path: Path) -> None:
        import os
        import signal
        import time

        from _provision import writer_child

        from tests.unit.test_provision_write import PROVISION_DIR

        marker = writer_child.CHILD_WRITE_STARTED_MARKER
        ready_file = tmp_path / "child_started"
        release_file = tmp_path / "child_release"

        # Fake `sudo` inside tmp_path (permitted by conftest.py) that ignores SIGINT & SIGTERM,
        # signals readiness, then emits CHILD_WRITE_STARTED_MARKER only after release.
        fake_sudo = tmp_path / "sudo"
        fake_sudo.write_text(
            f"""#!{sys.executable}
import signal, sys, time
from pathlib import Path

signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
sys.stderr.write("starting child...\\n")
sys.stderr.flush()
Path({str(ready_file)!r}).write_text("ready", encoding="ascii")
deadline = time.monotonic() + 15.0
while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
    time.sleep(0.02)
sys.stderr.write({marker!r} + "\\n")
sys.stderr.write("writing done\\n")
sys.stderr.flush()
sys.stdout.write('{{"gpt_guid": "0", "total_bytes": 0, "total_seconds": 0.0}}')
sys.stdout.flush()
""",
            encoding="utf-8",
        )
        fake_sudo.chmod(0o700)

        dummy_plan = tmp_path / "plan.json"
        dummy_plan.write_text("{}", encoding="utf-8")

        parent_script = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
from _provision import writer, writer_child

try:
    writer.run_sudo_writer_child(Path({str(dummy_plan)!r}))
    print("DONE")
except writer_child.PreWriteInterruptError:
    print("UNTOUCHED")
except KeyboardInterrupt:
    print("INTERRUPTED")
"""
        env = dict(os.environ)
        env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.Popen(
            [sys.executable, "-c", parent_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not ready_file.exists():
                time.sleep(0.02)
            assert ready_file.exists(), "fake sudo child did not start"

            # Deliver TWO real SIGINTs to the parent before releasing the child to emit the marker.
            os.kill(proc.pid, signal.SIGINT)
            time.sleep(0.15)
            os.kill(proc.pid, signal.SIGINT)
            time.sleep(0.15)
            release_file.write_text("go", encoding="ascii")
            out, err = proc.communicate(timeout=15)
        finally:
            release_file.write_text("go", encoding="ascii")
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        assert out.strip() == "INTERRUPTED", f"stdout={out!r} stderr={err!r}"

    def test_l6_enrol_lost_token_answer_preserves_working_token_on_mounted_enrolled_card(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        import dataclasses

        from _provision import disks, fleet_client, ledger, writer

        _b, _c, batch, _s, disk_path, d, w = _write_offline_medium(tmp_path)
        real_tr = _asgi_transport(real_fleet_client)

        # First enrol succeeds -> station has working token T_work on the medium.
        res1 = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real_tr,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d),
            _allow_sparse_file_for_tests=True,
        )
        working_tid = res1.token_id

        # Simulate an older unrevoked token recorded in the latest `enrolled` ledger line
        # so the operator is told to re-run `enrol`, AND the desktop has mounted the card.
        csrf = {"X-Silvasonic-Csrf": "1"}
        stale_tok = real_fleet_client.post(
            "/api/v1/station-tokens",
            json={"name": "Offline One stale", "station_id": w.station_id},
            headers=csrf,
        )
        assert stale_tok.status_code == 201
        stale_tid = str(stale_tok.json()["id"])

        lp = ledger.ledger_path_for_batch(batch)
        ledger.record_enrolled(
            lp,
            batch_id=w.batch_id,
            station_id=w.station_id,
            name="Offline One",
            host=w.host,
            bundle_release=w.bundle_release,
            bundle_sha256="a" * 64,
            medium=ledger.MediumRecord(
                model=d.model, size_bytes=d.size_bytes, serial=d.serial, gpt_guid=w.gpt_guid
            ),
            token_id=working_tid,
            token_prefix=res1.token_prefix,
            unrevoked_token_ids=(stale_tid,),
        )

        ch = disks.DiskChild(
            path=f"{disk_path}6",
            name="sdx6",
            node_type="part",
            fstype="ext4",
            label="data",
            partlabel="data",
            size_bytes=1,
            is_swap=False,
            mountpoints=("/run/media/op/data",),
        )
        mounted_d = dataclasses.replace(d, children=(ch,))

        def _lose_post(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            r = real_tr(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                raise fleet_client.FleetUnavailableError("connection reset after POST")
            return r

        with pytest.raises(fleet_client.FleetUnavailableError):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_lose_post,
                facts_reader=lambda: [mounted_d],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(mounted_d),
                _allow_sparse_file_for_tests=True,
            )

        # The newly minted stray token was revoked, while the working token stays live!
        live_ids = {
            t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        }
        assert working_tid in live_ids, f"working token on medium was revoked! live={live_ids}"
        assert len(live_ids) == 2  # working_tid + stale_tid (new stray revoked)
        disk_path.unlink(missing_ok=True)


class TestReview3FindingsL4AndL7:
    """Red-first regression tests for Review 3 low findings L4 (502/503/504) and L7 (marker)."""

    @pytest.mark.parametrize("gateway_status", [502, 503, 504])
    def test_r3_l4_gateway_error_on_token_request_is_lost_answer_in_enrol_write_replace(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        gateway_status: int,
    ) -> None:
        """L4 (R20): HTTP 502/503/504 on POST /station-tokens is treated as a lost answer."""
        from _provision import fleet_client, ledger, writer

        real_tr = _asgi_transport(real_fleet_client)

        def _gateway_after_mint(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            r = real_tr(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                return gateway_status, {}, b"<html>gateway error</html>"
            return r

        # 1. enrol: mints on server, gets 502/503/504 -> treats as lost answer, revokes stray.
        sub_e = tmp_path / f"enrol_{gateway_status}"
        sub_e.mkdir()
        _be, _ce, batch_e, _se, disk_e_path, d_e, w_e = _write_offline_medium(
            sub_e,
            station_names=(f"Enrol {gateway_status}",),
            station_name=f"Enrol {gateway_status}",
        )
        try:
            with pytest.raises(fleet_client.FleetUnavailableError):
                writer.enrol_station(
                    batch_e,
                    station_name=f"Enrol {gateway_status}",
                    device=disk_e_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_gateway_after_mint,
                    facts_reader=lambda: [d_e],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=_enrol_child_for(d_e),
                    _allow_sparse_file_for_tests=True,
                )
            enrol_tokens = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w_e.station_id
            ]
            assert enrol_tokens == [], f"stray token survived {gateway_status}: {enrol_tokens}"
        finally:
            disk_e_path.unlink(missing_ok=True)

        # 2. write: PUT succeeds, POST gets 502/503/504 -> finishes pending with may_exist=True.
        sub_w = tmp_path / f"write_{gateway_status}"
        sub_w.mkdir()
        built_w, cache_w, batch_w, sec_w = _setup_batch_and_cache(
            sub_w, station_names=(f"Write {gateway_status}",)
        )
        disk_w_path = _make_sparse_disk(sub_w / "w.raw")
        d_w = _disk_info_for_sparse(disk_w_path, serial=f"W-GW-{gateway_status}")
        try:
            res_w = writer.write_station(
                batch_w,
                station_name=f"Write {gateway_status}",
                device=disk_w_path,
                cache_dir=cache_w,
                keyring_path=built_w.keyring_path,
                secret_command=str(sec_w),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_gateway_after_mint,
                facts_reader=lambda: [d_w],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_w),
                _allow_sparse_file_for_tests=True,
            )
            assert res_w.token_status == "pending"
            w_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_w))
            assert w_events[-1].token_may_exist_on_server is True
        finally:
            disk_w_path.unlink(missing_ok=True)

        # 3. replace: PUT succeeds, POST gets 502/503/504 -> finishes pending with may_exist=True.
        sub_r = tmp_path / f"replace_{gateway_status}"
        sub_r.mkdir()
        built_r, cache_r, batch_r, sec_r = _setup_batch_and_cache(
            sub_r, station_names=(f"Replace {gateway_status}",)
        )
        disk_r1 = _make_sparse_disk(sub_r / "r1.raw")
        d_r1 = _disk_info_for_sparse(disk_r1, serial=f"R1-GW-{gateway_status}")
        disk_r2 = _make_sparse_disk(sub_r / "r2.raw")
        d_r2 = _disk_info_for_sparse(disk_r2, serial=f"R2-GW-{gateway_status}")
        try:
            w_orig = writer.write_station(
                batch_r,
                station_name=f"Replace {gateway_status}",
                device=disk_r1,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                facts_reader=lambda: [d_r1],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r1),
                _allow_sparse_file_for_tests=True,
            )
            assert w_orig.token_status == "minted"
            res_r = writer.replace_station(
                batch_r,
                station_name=f"Replace {gateway_status}",
                device=disk_r2,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_gateway_after_mint,
                facts_reader=lambda: [d_r2],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r2),
                _allow_sparse_file_for_tests=True,
            )
            assert res_r.token_status == "pending"
            r_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_r))
            assert r_events[-1].token_may_exist_on_server is True
        finally:
            disk_r1.unlink(missing_ok=True)
            disk_r2.unlink(missing_ok=True)

    def test_r3_l7_real_runner_malformed_result_after_marker_is_not_pre_write_refusal(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """L7: after real child emits write-started marker, bad result JSON is NOT pre-write."""
        from _provision import disks, ledger, writer

        class _MalformedAfterMarkerPopen:
            def __init__(self, out: bytes, err: bytes) -> None:
                self.stdout = io.BytesIO(out)
                self.stderr = io.BytesIO(err)
                self.returncode = 0

            def __enter__(self) -> _MalformedAfterMarkerPopen:
                return self

            def __exit__(self, *_a: Any) -> bool:
                return False

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                return 0

        real_popen = subprocess.Popen

        def _fake_sudo_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "sudo":
                return _MalformedAfterMarkerPopen(
                    b'{"gpt_guid":"g","total_bytes":"n/a","total_seconds":1}',
                    (writer.CHILD_WRITE_STARTED_MARKER + "\nwriting\n").encode("utf-8"),
                )
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(writer.subprocess, "Popen", _fake_sudo_popen)

        # 1. Direct probe: run_sudo_writer_child raises WriteError (not raw ValueError).
        with pytest.raises(writer.WriteError):
            writer.run_sudo_writer_child(tmp_path / "plan.json")

        # 2. Full write_station with real runner (child_runner=None): must NOT raise
        #    DiskRefusalError(RULE_PRE_WRITE), must NOT revoke the minted token, and must
        #    NOT mark the started attempt as pre-write refused!
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("L7 Card",))
        disk_path = _make_sparse_disk(tmp_path / "l7.raw")
        d = _disk_info_for_sparse(disk_path, serial="L7-CARD-1")
        try:
            with pytest.raises(writer.WriteError) as exc_info:
                writer.write_station(
                    batch,
                    station_name="L7 Card",
                    device=disk_path,
                    cache_dir=cache,
                    keyring_path=built.keyring_path,
                    secret_command=str(sec),
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    child_runner=None,
                    _allow_sparse_file_for_tests=True,
                )
            assert not isinstance(exc_info.value, disks.DiskRefusalError)
            lp = ledger.ledger_path_for_batch(batch)
            events = ledger.read_ledger(lp)
            assert [ev.event for ev in events] == ["started"]
            claims = ledger.read_claims_readonly(lp)
            assert not ledger.is_started_event_refused(events[0], claims.get("L7 Card", {}))
            # Token was NOT revoked because the child already emitted CHILD_WRITE_STARTED_MARKER!
            live_ids = {
                t["id"]
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == events[0].station_id
            }
            assert events[0].token_id in live_ids
        finally:
            disk_path.unlink(missing_ok=True)


class TestPv8Unreadable201R5:
    """R5 (L5): a 201 with an unreadable body counts as a lost answer in enrol, write, replace."""

    def test_r5_l5_html_201_on_token_request_is_lost_answer_in_enrol_write_replace(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """R5 (L5): transport mints token and answers 201 HTML -> lost-answer path everywhere."""
        from _provision import fleet_client, ledger, writer

        real_tr = _asgi_transport(real_fleet_client)

        # 1a. enrol (cleanup succeeds): lists once, revokes stray token, zero live tokens left.
        methods: list[tuple[str, str]] = []

        def _html_201_after_mint(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            methods.append((m, u.split("/api/v1", 1)[-1]))
            r = real_tr(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                return 201, {"Content-Type": "text/html"}, b"<html>ok</html>"
            return r

        sub_e = tmp_path / "enrol_html201"
        sub_e.mkdir()
        _be, _ce, batch_e, _se, disk_e_path, d_e, w_e = _write_offline_medium(
            sub_e,
            station_names=("Enrol Html201",),
            station_name="Enrol Html201",
        )
        try:
            with pytest.raises(fleet_client.FleetUnavailableError):
                writer.enrol_station(
                    batch_e,
                    station_name="Enrol Html201",
                    device=disk_e_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_html_201_after_mint,
                    facts_reader=lambda: [d_e],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=_enrol_child_for(d_e),
                    _allow_sparse_file_for_tests=True,
                )
            enrol_tokens = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w_e.station_id
            ]
            assert enrol_tokens == [], f"stray token survived 201 HTML: {enrol_tokens}"
            post_idx = next(i for i, (m, _) in enumerate(methods) if m == "POST")
            assert [m for m, _ in methods[post_idx + 1 :]] == ["GET", "DELETE"], methods[post_idx:]
        finally:
            disk_e_path.unlink(missing_ok=True)

        # 1b. enrol (cleanup fails after 201 HTML): says and records token_may_exist_on_server.
        post_seen = {"done": False}

        def _html_201_then_down(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if post_seen["done"]:
                raise fleet_client.FleetUnavailableError("server down after 201 HTML")
            r = real_tr(m, u, h, b, t)
            if m == "POST" and u.endswith("/station-tokens"):
                post_seen["done"] = True
                return 201, {"Content-Type": "text/html"}, b"<html>ok</html>"
            return r

        sub_ef = tmp_path / "enrol_html201_fail"
        sub_ef.mkdir()
        _bef, _cef, batch_ef, _sef, disk_ef_path, d_ef, w_ef = _write_offline_medium(
            sub_ef,
            station_names=("Enrol Html201 Fail",),
            station_name="Enrol Html201 Fail",
        )
        enrol_fail_msgs: list[str] = []
        try:
            with pytest.raises(fleet_client.FleetUnavailableError):
                writer.enrol_station(
                    batch_ef,
                    station_name="Enrol Html201 Fail",
                    device=disk_ef_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_html_201_then_down,
                    facts_reader=lambda: [d_ef],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=_enrol_child_for(d_ef),
                    progress_fn=enrol_fail_msgs.append,
                    _allow_sparse_file_for_tests=True,
                )
            ef_tokens = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w_ef.station_id
            ]
            assert len(ef_tokens) == 1
            last_ef = ledger.read_ledger(ledger.ledger_path_for_batch(batch_ef))[-1]
            assert last_ef.token_status == "pending"
            assert last_ef.token_may_exist_on_server is True
            assert last_ef.token_pending_reason == "token_request_no_answer"
            said_ef = "\n".join(enrol_fail_msgs).lower()
            assert "may exist" in said_ef and "token: pending" in said_ef, said_ef
        finally:
            disk_ef_path.unlink(missing_ok=True)

        # 2. write: PUT succeeds, POST gets 201 HTML -> finishes pending with may_exist=True.
        sub_w = tmp_path / "write_html201"
        sub_w.mkdir()
        built_w, cache_w, batch_w, sec_w = _setup_batch_and_cache(
            sub_w, station_names=("Write Html201",)
        )
        disk_w_path = _make_sparse_disk(sub_w / "w.raw")
        d_w = _disk_info_for_sparse(disk_w_path, serial="W-HTML201")
        w_msgs: list[str] = []
        try:
            res_w = writer.write_station(
                batch_w,
                station_name="Write Html201",
                device=disk_w_path,
                cache_dir=cache_w,
                keyring_path=built_w.keyring_path,
                secret_command=str(sec_w),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_html_201_after_mint,
                facts_reader=lambda: [d_w],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_w),
                progress_fn=w_msgs.append,
                _allow_sparse_file_for_tests=True,
            )
            assert res_w.token_status == "pending"
            assert res_w.token_may_exist_on_server is True
            w_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_w))
            assert w_events[-1].token_may_exist_on_server is True
            assert any("may exist" in m.lower() for m in w_msgs), w_msgs
        finally:
            disk_w_path.unlink(missing_ok=True)

        # 3. replace: PUT succeeds, POST gets 201 HTML -> finishes pending with may_exist=True.
        sub_r = tmp_path / "replace_html201"
        sub_r.mkdir()
        built_r, cache_r, batch_r, sec_r = _setup_batch_and_cache(
            sub_r, station_names=("Replace Html201",)
        )
        disk_r1 = _make_sparse_disk(sub_r / "r1.raw")
        d_r1 = _disk_info_for_sparse(disk_r1, serial="R1-HTML201")
        disk_r2 = _make_sparse_disk(sub_r / "r2.raw")
        d_r2 = _disk_info_for_sparse(disk_r2, serial="R2-HTML201")
        r_msgs: list[str] = []
        try:
            w_orig = writer.write_station(
                batch_r,
                station_name="Replace Html201",
                device=disk_r1,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                facts_reader=lambda: [d_r1],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r1),
                _allow_sparse_file_for_tests=True,
            )
            assert w_orig.token_status == "minted"
            res_r = writer.replace_station(
                batch_r,
                station_name="Replace Html201",
                device=disk_r2,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_html_201_after_mint,
                facts_reader=lambda: [d_r2],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r2),
                progress_fn=r_msgs.append,
                _allow_sparse_file_for_tests=True,
            )
            assert res_r.token_status == "pending"
            assert res_r.token_may_exist_on_server is True
            r_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_r))
            assert r_events[-1].token_may_exist_on_server is True
            assert any("may exist" in m.lower() for m in r_msgs), r_msgs
        finally:
            disk_r1.unlink(missing_ok=True)
            disk_r2.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        ("label", "payload"),
        [
            ("empty_object", b"{}"),
            ("status_ok_object", b'{"status":"ok"}'),
            (
                "invalid_uuid",
                b'{"id":"not-a-uuid","token_prefix":"sft_ABCD","station_id":"REPLACE_SID","token":"sft_0123456789abcdef"}',
            ),
            (
                "other_station",
                b'{"id":"0190d3c0-0000-7000-8000-000000000001","token_prefix":"sft_ABCD",'
                b'"station_id":"0190d3c0-0000-7000-8000-000000000002",'
                b'"token":"sft_0123456789abcdef"}',
            ),
            ("huge_number", b'{"id":' + b"9" * 5000 + b"}"),
            ("deep_nesting", b"[" * 200_000),
        ],
    )
    def test_r5_l2_json_object_without_valid_token_is_lost_answer_in_enrol_write_replace(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        label: str,
        payload: bytes,
    ) -> None:
        """L2 (R5): 201 JSON object lacking a valid token triggers lost-answer path everywhere."""
        from _provision import fleet_client, ledger, writer

        real_tr = _asgi_transport(real_fleet_client)

        def _make_tr(
            sid_for_payload: str | None = None,
        ) -> Any:
            def _tr(
                m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
            ) -> tuple[int, Mapping[str, str], bytes]:
                r = real_tr(m, u, h, b, t)
                if m == "POST" and u.endswith("/station-tokens"):
                    raw = payload
                    if sid_for_payload is not None and b"REPLACE_SID" in raw:
                        raw = raw.replace(b"REPLACE_SID", sid_for_payload.encode("ascii"))
                    elif b"REPLACE_SID" in raw and b is not None:
                        req_sid = json.loads(b.decode("utf-8"))["station_id"]
                        raw = raw.replace(b"REPLACE_SID", req_sid.encode("ascii"))
                    return 201, {"Content-Type": "application/json"}, raw
                return r

            return _tr

        # 1. enrol: lists once and revokes stray token -> zero live tokens remain.
        sub_e = tmp_path / f"enrol_{label}"
        sub_e.mkdir()
        _be, _ce, batch_e, _se, disk_e, d_e, w_e = _write_offline_medium(
            sub_e,
            station_names=(f"Enrol {label}",),
            station_name=f"Enrol {label}",
        )
        try:
            with pytest.raises(fleet_client.FleetUnavailableError):
                writer.enrol_station(
                    batch_e,
                    station_name=f"Enrol {label}",
                    device=disk_e,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_make_tr(w_e.station_id),
                    facts_reader=lambda: [d_e],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=_enrol_child_for(d_e),
                    _allow_sparse_file_for_tests=True,
                )
            enrol_tokens = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w_e.station_id
            ]
            assert enrol_tokens == [], f"stray token survived {label}: {enrol_tokens}"
        finally:
            disk_e.unlink(missing_ok=True)

        # 2. write: finishes pending with token_may_exist_on_server=True.
        sub_w = tmp_path / f"write_{label}"
        sub_w.mkdir()
        built_w, cache_w, batch_w, sec_w = _setup_batch_and_cache(
            sub_w, station_names=(f"Write {label}",)
        )
        disk_w = _make_sparse_disk(sub_w / "w.raw")
        d_w = _disk_info_for_sparse(disk_w, serial=f"W-{label}")
        try:
            res_w = writer.write_station(
                batch_w,
                station_name=f"Write {label}",
                device=disk_w,
                cache_dir=cache_w,
                keyring_path=built_w.keyring_path,
                secret_command=str(sec_w),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_make_tr(),
                facts_reader=lambda: [d_w],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_w),
                _allow_sparse_file_for_tests=True,
            )
            assert res_w.token_status == "pending"
            assert res_w.token_may_exist_on_server is True
            w_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_w))
            assert w_events[-1].token_may_exist_on_server is True
        finally:
            disk_w.unlink(missing_ok=True)

        # 3. replace: finishes pending with token_may_exist_on_server=True.
        sub_r = tmp_path / f"replace_{label}"
        sub_r.mkdir()
        built_r, cache_r, batch_r, sec_r = _setup_batch_and_cache(
            sub_r, station_names=(f"Replace {label}",)
        )
        disk_r1 = _make_sparse_disk(sub_r / "r1.raw")
        d_r1 = _disk_info_for_sparse(disk_r1, serial=f"R1-{label}")
        disk_r2 = _make_sparse_disk(sub_r / "r2.raw")
        d_r2 = _disk_info_for_sparse(disk_r2, serial=f"R2-{label}")
        try:
            w_orig = writer.write_station(
                batch_r,
                station_name=f"Replace {label}",
                device=disk_r1,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=real_tr,
                facts_reader=lambda: [d_r1],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r1),
                _allow_sparse_file_for_tests=True,
            )
            assert w_orig.token_status == "minted"
            res_r = writer.replace_station(
                batch_r,
                station_name=f"Replace {label}",
                device=disk_r2,
                cache_dir=cache_r,
                keyring_path=built_r.keyring_path,
                secret_command=str(sec_r),
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_make_tr(w_orig.station_id),
                facts_reader=lambda: [d_r2],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d_r2),
                _allow_sparse_file_for_tests=True,
            )
            assert res_r.token_status == "pending"
            assert res_r.token_may_exist_on_server is True
            r_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_r))
            assert r_events[-1].token_may_exist_on_server is True
        finally:
            disk_r1.unlink(missing_ok=True)
            disk_r2.unlink(missing_ok=True)


class TestPv8EnrolExceptionRevocationR4:
    """R4 (L4): enrol revokes minted token on all four exception types from the real runner."""

    @pytest.mark.parametrize(
        "exc_kind",
        ["ValueError", "FileNotFoundError", "PermissionError", "SecretLeakError"],
    )
    def test_r4_l4_real_runner_four_exception_types_revoke_minted_token_and_reraise(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        exc_kind: str,
    ) -> None:
        """R4 (L4): valerr + FileNotFoundError/PermissionError/SecretLeakError revoke & reraise."""
        from _provision import writer
        from _provision.secrets import SecretLeakError

        exc_map: dict[str, type[Exception]] = {
            "ValueError": ValueError,
            "FileNotFoundError": FileNotFoundError,
            "PermissionError": PermissionError,
            "SecretLeakError": SecretLeakError,
        }
        exc_cls = exc_map[exc_kind]

        _b, _c, batch, _s, disk_path, d, w = _write_offline_medium(
            tmp_path,
            station_names=(f"Enrol {exc_kind}",),
            station_name=f"Enrol {exc_kind}",
        )

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise exc_cls("late")

        monkeypatch.setattr(writer, "run_sudo_enrol_child", _boom)
        try:
            with pytest.raises(exc_cls, match="late"):
                writer.enrol_station(
                    batch,
                    station_name=f"Enrol {exc_kind}",
                    device=disk_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=None,
                    _allow_sparse_file_for_tests=True,
                )
            live = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w.station_id
            ]
            assert live == [], f"token stayed live after {exc_kind}: {live}"
        finally:
            disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "exc_kind",
        ["ValueError", "FileNotFoundError", "PermissionError", "SecretLeakError"],
    )
    def test_r4_l4_real_runner_exception_after_sentinel_keeps_minted_token_and_reraise(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        exc_kind: str,
    ) -> None:
        """R4 (L4): once sentinel exists (cannot tell if written), token stays valid on reraise."""
        from _provision import writer, writer_child
        from _provision.secrets import SecretLeakError

        exc_map: dict[str, type[Exception]] = {
            "ValueError": ValueError,
            "FileNotFoundError": FileNotFoundError,
            "PermissionError": PermissionError,
            "SecretLeakError": SecretLeakError,
        }
        exc_cls = exc_map[exc_kind]

        _b, _c, batch, _s, disk_path, d, w = _write_offline_medium(
            tmp_path,
            station_names=(f"Sentinel {exc_kind}",),
            station_name=f"Sentinel {exc_kind}",
        )

        def _boom_after_sentinel(plan_path: Path, **_k: Any) -> Any:
            (plan_path.parent / writer_child.ENROL_FLEET_ENV_SENTINEL_NAME).write_text(
                "1", encoding="ascii"
            )
            raise exc_cls("after-sentinel")

        monkeypatch.setattr(writer, "run_sudo_enrol_child", _boom_after_sentinel)
        try:
            with pytest.raises(exc_cls, match="after-sentinel"):
                writer.enrol_station(
                    batch,
                    station_name=f"Sentinel {exc_kind}",
                    device=disk_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=None,
                    _allow_sparse_file_for_tests=True,
                )
            live = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w.station_id
            ]
            assert len(live) == 1, f"token should stay valid after sentinel for {exc_kind}: {live}"
        finally:
            disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("failure_kind", ["oserror", "keyboard_interrupt"])
    def test_r4_m1_enrol_revokes_minted_token_when_failure_happens_between_staging_and_runner(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        failure_kind: str,
    ) -> None:
        """M1 (R4): failure in save_enrol_plan (after staging, before child) revokes token once."""
        from _provision import writer

        _b, _c, batch, _s, disk_path, d, w = _write_offline_medium(
            tmp_path,
            station_names=(f"Enrol Plan {failure_kind}",),
            station_name=f"Enrol Plan {failure_kind}",
        )
        real_tr = _asgi_transport(real_fleet_client)
        deletes: list[str] = []

        def _spy_tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                deletes.append(u)
            return real_tr(m, u, h, b, t)

        def _fail_save(*_a: Any, **_k: Any) -> None:
            if failure_kind == "oserror":
                raise OSError(28, "No space left on device")
            raise KeyboardInterrupt()

        monkeypatch.setattr(writer, "save_enrol_plan", _fail_save)
        expected_exc: type[BaseException] = (
            OSError if failure_kind == "oserror" else writer.PreWriteInterruptError
        )
        try:
            with pytest.raises(expected_exc):
                writer.enrol_station(
                    batch,
                    station_name=f"Enrol Plan {failure_kind}",
                    device=disk_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=_spy_tr,
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    enrol_child_runner=None,
                    _allow_sparse_file_for_tests=True,
                )
            live = [
                t
                for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                if t["station_id"] == w.station_id
            ]
            assert live == [], f"token stayed live after {failure_kind} in save_enrol_plan: {live}"
            assert len(deletes) == 1, f"expected single DELETE revocation, got {deletes}"
        finally:
            disk_path.unlink(missing_ok=True)
