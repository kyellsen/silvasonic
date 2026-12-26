"""Cross-cutting tests for ``enrol`` and ``replace`` (R17-R20, N7, N8)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings

from tests.unit.test_provision_enrol import (
    _debugfs_exists,
    _enrol_child_for,
    _write_child_for,
    _write_offline_medium,
)
from tests.unit.test_provision_replace import _make_station_report, _read_token_from_medium
from tests.unit.test_provision_write import (
    CANARY_GW_HASH,
    CANARY_WIFI_PSK,
    LAYOUT_DIR,
    PROVISION_DIR,
    PROVISION_SCRIPT,
    REPO_ROOT,
    SLOT_DIR,
    _asgi_transport,
    _debugfs_cat,
    _disk_info_for_sparse,
    _make_sparse_disk,
    _sparse_disk_fingerprint,
)

pytestmark = [pytest.mark.unit]

ADMIN_URL = "https://fleet-admin.example.invalid"


@pytest.fixture
def real_fleet_client(tmp_path: Path) -> Iterator[TestClient]:
    """Real ``central/fleet`` FastAPI admin app in-process on SQLite."""
    db_path = tmp_path / "fleet.db"
    settings = FleetServerSettings(
        DB_PATH=db_path,
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
    app = create_app(settings)
    with TestClient(
        app,
        base_url=ADMIN_URL,
        follow_redirects=False,
    ) as tc:
        yield tc


def _wait_for_file(path: Path, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.05)
    raise TimeoutError(f"timed out waiting for sync file {path}")


class TestConcurrencyClaimsAndLocksR17:
    """R17: two OS processes never work on one station or one disk (enrol & replace)."""

    @pytest.mark.parametrize("holder_cmd", ["enrol", "replace"])
    def test_r17_two_processes_on_same_station_claims_collide(
        self, tmp_path: Path, real_fleet_client: TestClient, holder_cmd: str
    ) -> None:
        """R17: live process holding station claim blocks concurrent enrol and replace."""
        from _provision import ledger, writer

        built, cache, batch, sec, disk_path, disk, _w_res = _write_offline_medium(
            tmp_path, serial="CONC-CARD-1"
        )
        ready_file = tmp_path / "holder_ready"
        release_file = tmp_path / "holder_release"

        holder_script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
sys.path.insert(0, {str(LAYOUT_DIR)!r})
sys.path.insert(0, {str(SLOT_DIR)!r})
from _provision import ledger

lp = ledger.ledger_path_for_batch(Path({str(batch)!r}))
candidates = [("Offline One", "silvasonic-offline-one")]
if {holder_cmd!r} == "enrol":
    ledger.reserve_station_for_enrol(
        lp, batch_id="bench-2027", candidates=candidates, station_name="Offline One"
    )
else:
    ledger.reserve_station_for_replace(
        lp, batch_id="bench-2027", candidates=candidates, station_name="Offline One"
    )
Path({str(ready_file)!r}).write_text("ready", encoding="ascii")
deadline = time.monotonic() + 30.0
while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
    time.sleep(0.05)
ledger.release_station_reservation(lp, "Offline One")
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_file(ready_file)
            tr = _asgi_transport(real_fleet_client)

            # Second process attempting `enrol` on the same station -> refused!
            with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                writer.enrol_station(
                    batch,
                    station_name="Offline One",
                    device=disk_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p: pytest.fail("must not confirm while claimed"),
                    enrol_child_runner=_enrol_child_for(disk),
                    _allow_sparse_file_for_tests=True,
                )

            # Second process attempting `replace` on the same station -> refused!
            p2 = _make_sparse_disk(tmp_path / "other_target.raw")
            d2 = _disk_info_for_sparse(p2, serial="CONC-CARD-2")
            with pytest.raises(ledger.LedgerError, match="active claim held by live process"):
                writer.replace_station(
                    batch,
                    station_name="Offline One",
                    device=p2,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [d2],
                    confirm_fn=lambda _p: pytest.fail("must not confirm while claimed"),
                    child_runner=_write_child_for(d2),
                    _allow_sparse_file_for_tests=True,
                )
            p2.unlink(missing_ok=True)
        finally:
            release_file.write_text("go", encoding="ascii")
            _out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, err
        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("mode", ["enrol", "replace"])
    def test_r17_two_processes_on_same_disk_flock_collides(self, tmp_path: Path, mode: str) -> None:
        """R17: two OS processes opening the same disk collide on flock (RULE_BUSY)."""
        from _provision import disks, staging, writer_child

        built, cache, batch, sec, disk_path, disk, w_res = _write_offline_medium(
            tmp_path, serial="LOCK-DISK-1"
        )
        before = _sparse_disk_fingerprint(disk_path)
        ready_file = tmp_path / "disk_locked"
        release_file = tmp_path / "disk_release"

        # Process 1 holds the exclusive device lock (using writer_child._exclusive_device_handle).
        locker_script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
sys.path.insert(0, {str(LAYOUT_DIR)!r})
sys.path.insert(0, {str(SLOT_DIR)!r})
from _provision import writer_child

rp = Path({str(disk_path.resolve())!r})
st = rp.stat()
with writer_child._exclusive_device_handle(
    rp,
    expected_st_rdev=st.st_rdev,
    expected_st_ino=st.st_ino,
    allow_regular_file=True,
):
    Path({str(ready_file)!r}).write_text("locked", encoding="ascii")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not Path({str(release_file)!r}).exists():
        time.sleep(0.05)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", locker_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_file(ready_file)
            if mode == "enrol":
                with staging.stage_fleet_credentials(
                    fleet_url="https://fleet.example.invalid",
                    fleet_token="sft_locktesttoken0123456789abcdef0123456789",
                    silvasonic_gid=450,
                ) as creds:
                    plan = writer_child.EnrolPlan(
                        device_path=str(disk_path),
                        expected_real_path=str(disk_path.resolve()),
                        expected_model=disk.model,
                        expected_serial=disk.serial,
                        expected_size_bytes=disk.size_bytes,
                        expected_st_rdev=disk.st_rdev,
                        expected_st_ino=disk.st_ino,
                        expected_station_id=w_res.station_id,
                        fleet_env_path=str(creds.fleet_env_path),
                        fleet_token_path=str(creds.fleet_token_path),
                        expected_silvasonic_gid=450,
                        explicit_device=True,
                        check_inspected_contents=False,
                    )
                    with pytest.raises(disks.DiskRefusalError) as exc_info:
                        writer_child.execute_enrol_plan(
                            plan,
                            facts_reader=lambda: [disk],
                            _allow_sparse_file_for_tests=True,
                        )
                    assert exc_info.value.rule == disks.RULE_BUSY
            else:
                from _provision import writer

                with pytest.raises(disks.DiskRefusalError) as exc_info:
                    writer.replace_station(
                        batch,
                        station_name="Offline One",
                        device=disk_path,
                        keyring_path=built.keyring_path,
                        cache_dir=cache,
                        secret_command=[str(sec)],
                        facts_reader=lambda: [disk],
                        confirm_fn=lambda _p: "LOCK-DISK-1",
                        child_runner=_write_child_for(disk),
                        _allow_sparse_file_for_tests=True,
                    )
                assert exc_info.value.rule == disks.RULE_BUSY
            assert _sparse_disk_fingerprint(disk_path) == before
        finally:
            release_file.write_text("go", encoding="ascii")
            _out, err = proc.communicate(timeout=30)
            assert proc.returncode == 0, err
        disk_path.unlink(missing_ok=True)


class TestZeroSecretLeaksR18:
    """R18: zero secrets in outputs, errors, logs, ledger, plans, or env across enrol & replace."""

    def test_r18_no_secrets_in_enrol_and_replace_success_and_failure_outputs(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R18: sweep all outputs, logs, errors, ledger, plans, and /dev/shm on success & fail."""
        from _provision import fleet_client, ledger, writer
        from silvasonic_layout import table

        caplog.set_level(logging.DEBUG)
        base_tr = _asgi_transport(real_fleet_client)
        minted_secrets: list[str] = []
        captured_plans: list[str] = []

        def _spy_transport(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            status, rh, rb = base_tr(m, u, h, b, t)
            if m == "POST" and status == 201:
                doc = json.loads(rb.decode("utf-8"))
                if isinstance(doc.get("token"), str):
                    minted_secrets.append(doc["token"])
            return status, rh, rb

        built, cache, batch, sec, card1_path, card1_disk, _w_res = _write_offline_medium(
            tmp_path, serial="SEC-CARD-1", disk_name="card1.raw"
        )
        progress_lines: list[str] = []
        error_texts: list[str] = []

        def _capture_enrol_child(disk_obj: Any, **kw: Any) -> Any:
            inner = _enrol_child_for(disk_obj, **kw)

            def _c(plan_path: Path, **ckw: Any) -> Any:
                captured_plans.append(plan_path.read_text(encoding="utf-8"))
                return inner(plan_path, **ckw)

            return _c

        def _capture_write_child(disk_obj: Any, **kw: Any) -> Any:
            inner = _write_child_for(disk_obj, **kw)

            def _c(plan_path: Path, **ckw: Any) -> Any:
                captured_plans.append(plan_path.read_text(encoding="utf-8"))
                return inner(plan_path, **ckw)

            return _c

        # 1. Enrol failure (killed before write_token) -> secret never in error/progress/plan.
        with pytest.raises(RuntimeError) as exc_ef:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=card1_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_spy_transport,
                facts_reader=lambda: [card1_disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_capture_enrol_child(
                    card1_disk,
                    _step_hook=lambda pt: (
                        (_ for _ in ()).throw(RuntimeError("injected enrol fail"))
                        if pt == "before_write_token"
                        else None
                    ),
                ),
                progress_fn=progress_lines.append,
                _allow_sparse_file_for_tests=True,
            )
        error_texts.append(str(exc_ef.value))

        # 2. Enrol success.
        enrol_res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=card1_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_spy_transport,
            facts_reader=lambda: [card1_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_capture_enrol_child(card1_disk),
            progress_fn=progress_lines.append,
            _allow_sparse_file_for_tests=True,
        )
        enrol_json = json.dumps(enrol_res.to_dict())

        # 3. Replace failure (child fails after clear) -> secret never leaked.
        card2_path = _make_sparse_disk(tmp_path / "card2.raw")
        card2_disk = _disk_info_for_sparse(card2_path, serial="SEC-CARD-2")
        with pytest.raises(RuntimeError) as exc_rf:
            writer.replace_station(
                batch,
                station_name="Offline One",
                device=card2_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_spy_transport,
                facts_reader=lambda: [card2_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_capture_write_child(
                    card2_disk,
                    _step_hook=lambda pt: (
                        (_ for _ in ()).throw(RuntimeError("injected replace fail"))
                        if pt == "after_bootsel"
                        else None
                    ),
                ),
                progress_fn=progress_lines.append,
                _allow_sparse_file_for_tests=True,
            )
        error_texts.append(str(exc_rf.value))

        # 4. Replace success with revocation failure warning.
        def _fail_del_tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise fleet_client.FleetUnavailableError("revoke boom")
            return _spy_transport(m, u, h, b, t)

        rep_res = writer.replace_station(
            batch,
            station_name="Offline One",
            device=card2_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_del_tr,
            facts_reader=lambda: [card2_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_capture_write_child(card2_disk),
            progress_fn=progress_lines.append,
            _allow_sparse_file_for_tests=True,
        )
        rep_json = json.dumps(rep_res.to_dict())

        # Collect private keys & encryption key written onto card2 as additional canaries.
        parsed2 = table.parse_gpt(card2_path)
        data_off2 = next(p for p in parsed2.partitions if p.label == "data").start_lba * 512
        enc_key_2 = (
            _debugfs_cat(card2_path, data_off2, "/identity/credentials/encryption-key")
            .decode("ascii")
            .strip()
        )
        ssh_priv_2 = (
            _debugfs_cat(card2_path, data_off2, "/host/ssh/ssh_host_ed25519_key")
            .decode("utf-8")
            .strip()
        )

        assert len(minted_secrets) >= 3
        canaries = [
            CANARY_GW_HASH,
            CANARY_WIFI_PSK,
            enc_key_2,
            ssh_priv_2,
            *minted_secrets,
        ]
        captured_io = capsys.readouterr()
        ledger_text = ledger.ledger_path_for_batch(batch).read_text(encoding="utf-8")
        haystacks = {
            "stdout": captured_io.out,
            "stderr": captured_io.err,
            "progress": "\n".join(progress_lines),
            "errors": "\n".join(error_texts),
            "caplog": caplog.text,
            "ledger": ledger_text,
            "enrol_json": enrol_json,
            "replace_json": rep_json,
            "plans": "\n".join(captured_plans),
        }
        for secret in canaries:
            assert secret
            for name, text in haystacks.items():
                assert secret not in text, f"secret leaked into {name}"

        # No leftover RAM staging directories in /dev/shm for our PID.
        leftovers = list(Path("/dev/shm").glob(f"silvasonic-provision-{os.getpid()}-*"))
        assert leftovers == []
        card1_path.unlink(missing_ok=True)
        card2_path.unlink(missing_ok=True)


class TestProofsN7AndN8AgainstRealFleetR19:
    """R19: N7 (offline -> enrol -> report 204) and N8 (replace -> old 401, new 204, 1 history)."""

    def test_r19_n7_written_offline_enrolled_and_report_accepted_by_real_fleet(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R19 (N7): written without server -> enrolled -> station report accepted (204)."""
        from _provision import writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, write_res = _write_offline_medium(
            tmp_path, station_names=("Bench N7",), station_name="Bench N7", serial="N7-CARD-1"
        )
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512

        # Offline medium has neither fleet.env nor fleet-token -> agent is skipped.
        assert not _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        assert not _debugfs_exists(disk_path, data_off, "/identity/credentials/fleet-token")

        # Now enrol against the real fleet application.
        enrol_res = writer.enrol_station(
            batch,
            station_name="Bench N7",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_asgi_transport(real_fleet_client),
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.station_id == write_res.station_id

        # Station reads station-id and fleet-token directly from the enrolled medium.
        sid_on_card = (
            _debugfs_cat(disk_path, data_off, "/identity/station-id").decode("ascii").strip()
        )
        tok_on_card = _read_token_from_medium(disk_path)
        assert sid_on_card == write_res.station_id

        # Station submits its report with the enrolled token -> accepted (204)!
        resp = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(sid_on_card, station_name="Bench N7"),
            headers={"Authorization": f"Bearer {tok_on_card}"},
        )
        assert resp.status_code == 204, resp.text

        # Real fleet server now shows the reported station under the same station_id.
        st_resp = real_fleet_client.get(f"/api/v1/stations/{sid_on_card}")
        assert st_resp.status_code == 200
        st_doc = st_resp.json()
        assert st_doc["id"] == sid_on_card
        assert st_doc["first_report_at"] is not None
        assert st_doc["last_report_at"] is not None
        assert st_doc["state"] == "ok"
        disk_path.unlink(missing_ok=True)

    def test_r19_n8_replaced_old_token_401_new_token_204_one_station_one_history(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R19 (N8): replaced -> old token 401, new token 204, one station with one history."""
        from _provision import writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Field N8",),
            station_name="Field N8",
            serial="N8-OLD-1",
            disk_name="old_n8.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        sid = w_res.station_id
        old_token = _read_token_from_medium(old_path)

        # Deliver station and submit first report from old card -> transitions to `reporting`.
        patch_r = real_fleet_client.patch(
            f"/api/v1/stations/{sid}",
            json={"lifecycle": "delivered"},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert patch_r.status_code == 200, patch_r.text

        r1 = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(sid, station_name="Field N8"),
            headers={"Authorization": f"Bearer {old_token}"},
        )
        assert r1.status_code == 204, r1.text

        st_before = real_fleet_client.get(f"/api/v1/stations/{sid}").json()
        assert st_before["lifecycle"] == "reporting"
        first_report_at = st_before["first_report_at"]
        assert first_report_at is not None

        # Replace medium onto a new card.
        new_path = _make_sparse_disk(tmp_path / "new_n8.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="N8-NEW-2")
        rep_res = writer.replace_station(
            batch,
            station_name="Field N8",
            device=new_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep_res.station_id == sid
        new_token = _read_token_from_medium(new_path)
        assert new_token != old_token

        # Old medium's token MUST answer 401!
        r_old = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(sid, station_name="Field N8"),
            headers={"Authorization": f"Bearer {old_token}"},
        )
        assert r_old.status_code == 401, r_old.text

        # New medium's token MUST be accepted (204)!
        r_new = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(sid, station_name="Field N8"),
            headers={"Authorization": f"Bearer {new_token}"},
        )
        assert r_new.status_code == 204, r_new.text

        # Server has EXACTLY ONE station with ONE continuous history!
        listed = real_fleet_client.get("/api/v1/stations").json()["items"]
        assert len(listed) == 1
        assert listed[0]["id"] == sid
        assert listed[0]["first_report_at"] == first_report_at
        assert listed[0]["lifecycle"] == "reporting"
        timeline = real_fleet_client.get(
            f"/api/v1/stations/{sid}/stats/detections/timeline?bucket=day"
        )
        assert timeline.status_code == 200
        assert len(timeline.json()["items"]) >= 1
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestCliJsonHelpAndDocsR20:
    """R20: --help names enrol & replace; --json output; provisioning.md AS-IS / TO-BE."""

    def test_r20_cli_help_names_enrol_and_replace(self) -> None:
        """R20: ``python3 deploy/provision/provision.py --help`` names both enrol and replace."""
        proc = subprocess.run(
            [sys.executable, str(PROVISION_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "enrol" in proc.stdout
        assert "replace" in proc.stdout

        for subcmd in ("enrol", "replace"):
            sub_proc = subprocess.run(
                [sys.executable, str(PROVISION_SCRIPT), subcmd, "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert sub_proc.returncode == 0, sub_proc.stderr
            assert "--station" in sub_proc.stdout
            assert "--json" in sub_proc.stdout

    def test_r20_cli_json_and_human_output_for_enrol_and_replace(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """R20 & R16: CLI --json output matches write; replace human mode prints known_hosts."""
        import provision as prov_cli
        from _provision import writer

        fake_enrol = writer.EnrolledMediumResult(
            batch_id="b1",
            station_id="0197a000-0000-7000-8000-000000000001",
            station_name="Alpha",
            host="silvasonic-alpha",
            device_path="/dev/sdb",
            gpt_guid="0197a000-0000-7000-8000-000000000099",
            token_id="0197a000-0000-7000-8000-0000000000aa",
            token_prefix="sft_abcd",
            token_status="minted",
            total_seconds=1.23,
        )
        monkeypatch.setattr(writer, "enrol_station", lambda *_a, **_kw: fake_enrol)
        rc_enrol = prov_cli.main(
            ["enrol", str(tmp_path / "b.toml"), "--station", "Alpha", "--json"]
        )
        assert rc_enrol == 0
        enrol_doc = json.loads(capsys.readouterr().out)
        assert enrol_doc["station_id"] == fake_enrol.station_id
        assert enrol_doc["token_status"] == "minted"
        assert enrol_doc["short_id"] == "000001"

        fake_replace = writer.ProvisionedMediumResult(
            batch_id="b1",
            station_id="0197a000-0000-7000-8000-000000000001",
            station_name="Alpha",
            host="silvasonic-alpha",
            device_path="/dev/sdb",
            gpt_guid="0197a000-0000-7000-8000-0000000000bb",
            bundle_release="0.14.0+12345678",
            token_id="0197a000-0000-7000-8000-0000000000cc",
            token_prefix="sft_efgh",
            token_status="minted",
            ssh_host_key_fingerprints={"ed25519": "SHA256:abc"},
            total_bytes=1024,
            total_seconds=2.34,
            known_hosts_remove_command="ssh-keygen -R silvasonic-alpha",
            known_hosts_lines=("silvasonic-alpha ssh-ed25519 AAAAC3NzaTest",),
            previous_medium={"serial": "OLD-1", "gpt_guid": "0197a000-0000-7000-8000-000000000099"},
        )
        monkeypatch.setattr(writer, "replace_station", lambda *_a, **_kw: fake_replace)

        rc_rep_json = prov_cli.main(
            ["replace", str(tmp_path / "b.toml"), "--station", "Alpha", "--json"]
        )
        assert rc_rep_json == 0
        rep_doc = json.loads(capsys.readouterr().out)
        assert rep_doc["station_id"] == fake_replace.station_id
        assert rep_doc["known_hosts_remove_command"] == "ssh-keygen -R silvasonic-alpha"
        assert rep_doc["known_hosts_lines"] == ["silvasonic-alpha ssh-ed25519 AAAAC3NzaTest"]
        assert rep_doc["previous_medium"]["serial"] == "OLD-1"

        rc_rep_human = prov_cli.main(["replace", str(tmp_path / "b.toml"), "--station", "Alpha"])
        assert rc_rep_human == 0
        human_out = capsys.readouterr().out
        assert "ssh-keygen -R silvasonic-alpha" in human_out
        assert "silvasonic-alpha ssh-ed25519 AAAAC3NzaTest" in human_out

    def test_r20_provisioning_guide_marks_enrol_and_replace_as_is_and_rest_to_be(self) -> None:
        """R20: provisioning.md documents enrol & replace AS-IS; status/deliver/retire TO-BE."""
        doc = (REPO_ROOT / "docs" / "deployment" / "provisioning.md").read_text(encoding="utf-8")
        assert "provision.py enrol" in doc
        assert "provision.py replace" in doc
        # Enrol and replace must be AS-IS sections, NOT listed under TO-BE.
        assert "`enrol`" in doc and "`replace`" in doc
        # Locate the TO-BE section and confirm enrol/replace moved to AS-IS while the rest stay.
        to_be_idx = doc.index("## 6. Batch Tracking and Lifecycle (TO-BE)")
        as_is_part = doc[:to_be_idx]
        to_be_part = doc[to_be_idx:]
        assert "enrol" in as_is_part.lower()
        assert "replace" in as_is_part.lower()
        assert "AS-IS" in as_is_part
        enrol_headings = [
            line
            for line in as_is_part.splitlines()
            if line.startswith("#") and "provision.py enrol" in line
        ]
        replace_headings = [
            line
            for line in as_is_part.splitlines()
            if line.startswith("#") and "provision.py replace" in line
        ]
        assert enrol_headings and all("AS-IS" in h and "TO-BE" not in h for h in enrol_headings)
        assert replace_headings and all("AS-IS" in h and "TO-BE" not in h for h in replace_headings)
        assert "status" in to_be_part and "deliver" in to_be_part and "retire" in to_be_part
        assert "provision.py enrol" not in to_be_part
        assert "provision.py replace" not in to_be_part
        # L2/L3 review_pv3c fixes reflected in the guide.
        assert "flock" in as_is_part
        assert "the next online run revokes it before minting a replacement" not in doc
