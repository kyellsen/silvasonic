"""Unit tests for ``provision.py replace`` (ADR-0057 §2.5, §2.7, R12-R16)."""

from __future__ import annotations

import copy
import datetime as dt
import json
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings

from tests.unit.test_provision_enrol import (
    _debugfs_exists,
    _enrol_child_for,
    _write_child_for,
    _write_offline_medium,
)
from tests.unit.test_provision_write import (
    REPO_ROOT,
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


def _make_station_report(
    station_id: str,
    *,
    station_name: str,
    sent_at: str | None = None,
) -> dict[str, Any]:
    """Build a valid ``StationReport`` from ``docs/api/fleet-openapi.yaml``."""
    spec_doc = yaml.safe_load(
        (REPO_ROOT / "docs" / "api" / "fleet-openapi.yaml").read_text(encoding="utf-8")
    )
    report = copy.deepcopy(spec_doc["components"]["examples"]["StationReport"]["value"])
    now_dt = dt.datetime.now(dt.UTC)
    now_iso = (
        sent_at
        if sent_at is not None
        else now_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
    )
    today_midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_midnight = today_midnight - dt.timedelta(days=1)
    report["id"] = str(uuid.uuid4())
    report["sent_at"] = now_iso
    report["station"]["id"] = station_id
    report["station"]["name"] = station_name
    report["status"]["time"] = now_iso
    # The example's segments are of 2027-01-01: the fleet server calls a microphone stalled
    # when its last segment is too old for the report's `sent_at`.
    report["status"]["recording"]["last_segment_at"] = now_iso
    for microphone in report["microphones"]:
        if microphone["recording"]["last_segment_at"] is not None:
            microphone["recording"]["last_segment_at"] = now_iso
    report["detection_timeline"] = {
        "bucket": "day",
        "timezone": "UTC",
        "items": [
            {
                "start": yesterday_midnight.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "detection_count": 412,
                "species_count": 19,
            },
            {
                "start": today_midnight.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "detection_count": 37,
                "species_count": 6,
            },
        ],
    }
    return report


def _read_token_from_medium(disk_path: Path) -> str:
    from silvasonic_layout import table

    parsed = table.parse_gpt(disk_path)
    data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
    return (
        _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token")
        .decode("ascii")
        .strip()
    )


class TestReplaceEligibilityAndIdentityR12:
    """R12: replaces written/enrolled/delivered; keeps id/name/host; §2.5 new items; refusals."""

    @pytest.mark.parametrize("initial_state", ["written", "enrolled", "delivered"])
    def test_r12_replaces_eligible_station_keeps_identity_and_regenerates_all_media_items(
        self, tmp_path: Path, real_fleet_client: TestClient, initial_state: str
    ) -> None:
        """R12: written/enrolled/delivered station keeps id/name/host; all §2.5 items are new."""
        from _provision import ledger, writer
        from silvasonic_layout import table

        tr = _asgi_transport(real_fleet_client)
        if initial_state == "enrolled":
            built, cache, batch, sec, old_path, old_disk, w_res = _write_offline_medium(
                tmp_path, serial="OLD-CARD-1", disk_name="old.raw", add_recording=True
            )
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=old_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [old_disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(old_disk),
                _allow_sparse_file_for_tests=True,
            )
            station_name = "Offline One"
        else:
            built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
                tmp_path,
                station_names=("Meadow North",),
                station_name="Meadow North",
                serial="OLD-CARD-1",
                disk_name="old.raw",
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                add_recording=True,
            )
            station_name = "Meadow North"
            if initial_state == "delivered":
                ledger.append_event(
                    ledger.ledger_path_for_batch(batch),
                    ledger.LedgerEvent(
                        event="delivered",
                        batch_id=w_res.batch_id,
                        station_id=w_res.station_id,
                        name=station_name,
                        host=w_res.host,
                        bundle_release=w_res.bundle_release,
                        bundle_sha256=built.bundle_sha256,
                        medium=ledger.MediumRecord(
                            model="Bench USB Reader",
                            size_bytes=old_path.stat().st_size,
                            serial="OLD-CARD-1",
                            gpt_guid=w_res.gpt_guid,
                        ),
                        token_id=w_res.token_id,
                        token_prefix=w_res.token_prefix,
                        token_status="minted",
                        ssh_host_key_fingerprints=w_res.ssh_host_key_fingerprints,
                    ),
                )

        old_parsed = table.parse_gpt(old_path)
        old_data_off = next(p for p in old_parsed.partitions if p.label == "data").start_lba * 512
        old_enc_key = _debugfs_cat(old_path, old_data_off, "/identity/credentials/encryption-key")
        old_token = _debugfs_cat(old_path, old_data_off, "/identity/credentials/fleet-token")
        old_mid = _debugfs_cat(old_path, old_data_off, "/host/machine-id")
        old_ssh_ed = _debugfs_cat(old_path, old_data_off, "/host/ssh/ssh_host_ed25519_key.pub")
        old_ssh_ec = _debugfs_cat(old_path, old_data_off, "/host/ssh/ssh_host_ecdsa_key.pub")
        old_ssh_rsa = _debugfs_cat(old_path, old_data_off, "/host/ssh/ssh_host_rsa_key.pub")

        new_path = _make_sparse_disk(tmp_path / "new.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-CARD-2")

        rep_res = writer.replace_station(
            batch,
            station_name=station_name,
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

        # Kept: station_id, name, host.
        assert rep_res.station_id == w_res.station_id
        assert rep_res.station_name == station_name
        assert rep_res.host == w_res.host

        # New per ADR-0057 §2.5 table.
        new_parsed = table.parse_gpt(new_path)
        new_data_off = next(p for p in new_parsed.partitions if p.label == "data").start_lba * 512
        new_root_a_off = (
            next(p for p in new_parsed.partitions if p.label == "root-a").start_lba * 512
        )
        new_root_b_off = (
            next(p for p in new_parsed.partitions if p.label == "root-b").start_lba * 512
        )

        assert rep_res.gpt_guid != w_res.gpt_guid
        assert (
            _debugfs_cat(new_path, new_data_off, "/identity/station-id").decode("ascii").strip()
            == w_res.station_id
        )
        assert (
            _debugfs_cat(new_path, new_data_off, "/host/hostname").decode("utf-8").strip()
            == w_res.host
        )
        assert (
            _debugfs_cat(new_path, new_data_off, "/identity/credentials/encryption-key")
            != old_enc_key
        )
        assert (
            _debugfs_cat(new_path, new_data_off, "/identity/credentials/fleet-token") != old_token
        )
        new_mid = _debugfs_cat(new_path, new_data_off, "/host/machine-id")
        assert new_mid != old_mid
        assert _debugfs_cat(new_path, new_root_a_off, "/etc/machine-id") == new_mid
        assert _debugfs_cat(new_path, new_root_b_off, "/etc/machine-id") == new_mid
        assert _debugfs_cat(new_path, new_data_off, "/host/ssh/ssh_host_ed25519_key.pub") != (
            old_ssh_ed
        )
        assert _debugfs_cat(new_path, new_data_off, "/host/ssh/ssh_host_ecdsa_key.pub") != (
            old_ssh_ec
        )
        assert _debugfs_cat(new_path, new_data_off, "/host/ssh/ssh_host_rsa_key.pub") != (
            old_ssh_rsa
        )
        assert _debugfs_exists(new_path, new_data_off, "/update/provisioned.json")
        assert not _debugfs_exists(
            new_path, new_data_off, "/silvasonic/recorder/mic0/data/raw/seg001.flac"
        )
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_r12_refuses_retired_unknown_and_never_written_stations(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R12: retired, unknown, and never-written stations are refused without touching disk."""
        from _provision import ledger, writer

        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Written One", "Never Written"),
            station_name="Written One",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_asgi_transport(real_fleet_client),
        )
        p = _make_sparse_disk(tmp_path / "target.raw")
        d = _disk_info_for_sparse(p, serial="TARGET-1")
        before = _sparse_disk_fingerprint(p)
        tr = _asgi_transport(real_fleet_client)

        common: dict[str, Any] = dict(
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: pytest.fail("must not confirm refused replace"),
            child_runner=_write_child_for(d),
            _allow_sparse_file_for_tests=True,
        )

        # Unknown station not in batch.
        with pytest.raises(ledger.LedgerError, match="not listed in batch"):
            writer.replace_station(batch, station_name="No Such Station", **common)

        # Never written station in batch.
        with pytest.raises(ledger.LedgerError, match="never been written"):
            writer.replace_station(batch, station_name="Never Written", **common)

        # Retired station in ledger.
        ledger.append_event(
            ledger.ledger_path_for_batch(batch),
            ledger.LedgerEvent(
                event="retired",
                batch_id=w_res.batch_id,
                station_id=w_res.station_id,
                name="Written One",
                host=w_res.host,
            ),
        )
        with pytest.raises(ledger.LedgerError, match="retired"):
            writer.replace_station(batch, station_name="Written One", **common)

        assert _sparse_disk_fingerprint(p) == before
        old_path.unlink(missing_ok=True)
        p.unlink(missing_ok=True)


class TestReplaceFleetOrderAndFailuresR13:
    """R13: second token first, write+readback, then revoke older; failures & offline."""

    def test_r13_second_token_minted_before_write_and_older_revoked_only_after_readback(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R13: during write both tokens exist; after read-back only the new token remains."""
        from _provision import writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Order Check",),
            station_name="Order Check",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        new_path = _make_sparse_disk(tmp_path / "new.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-ORDER-2")
        tokens_seen_mid_write: list[str] = []

        def _spy_child(plan_path: Path, **_kw: Any) -> Any:
            # Mid-write: old token MUST still be valid AND new token MUST already exist!
            live_now = [
                it["id"] for it in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
            ]
            tokens_seen_mid_write.extend(live_now)
            return _write_child_for(new_disk)(plan_path)

        rep_res = writer.replace_station(
            batch,
            station_name="Order Check",
            device=new_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_spy_child,
            _allow_sparse_file_for_tests=True,
        )
        assert len(tokens_seen_mid_write) == 2
        assert old_token_id in tokens_seen_mid_write
        assert rep_res.token_id in tokens_seen_mid_write

        # After read-back: ONLY the new token remains on the server!
        live_after = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live_after) == 1
        assert live_after[0]["id"] == rep_res.token_id
        assert live_after[0]["id"] != old_token_id
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("fail_point", ["before_clear_table", "after_bootsel"])
    def test_r13_failed_write_leaves_old_token_valid_and_revokes_new_token(
        self, tmp_path: Path, real_fleet_client: TestClient, fail_point: str
    ) -> None:
        """R13: write failure (before or after clearing) keeps old token valid and revokes new."""
        from _provision import writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Fail Write",),
            station_name="Fail Write",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        old_token_id = w_res.token_id
        new_path = _make_sparse_disk(tmp_path / "new.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-FAIL-2")

        def _boom(point: str) -> None:
            if point == fail_point:
                raise RuntimeError(f"boom at {fail_point}")

        with pytest.raises(RuntimeError, match=f"boom at {fail_point}"):
            writer.replace_station(
                batch,
                station_name="Fail Write",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk, _step_hook=_boom),
                _allow_sparse_file_for_tests=True,
            )

        # Old token STILL valid; new token REVOKED!
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [it["id"] for it in live] == [old_token_id]
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_r13_failed_revocation_is_reported_stored_in_ledger_and_done_by_next_replace(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R13: failed revocation warns, stays in ledger, and next replace revokes it."""
        from _provision import fleet_client, ledger, writer

        real_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Revoke Fail",),
            station_name="Revoke Fail",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real_tr,
        )
        old_tid = w_res.token_id
        assert old_tid is not None

        def _fail_delete(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise fleet_client.FleetUnavailableError("connection reset on revoke")
            return real_tr(m, u, h, b, t)

        p2 = _make_sparse_disk(tmp_path / "card2.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-2")
        msgs: list[str] = []
        rep1 = writer.replace_station(
            batch,
            station_name="Revoke Fail",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_delete,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2),
            progress_fn=msgs.append,
            _allow_sparse_file_for_tests=True,
        )
        # Warning reported AND stored in ledger.
        assert any(old_tid in m and "revoke" in m.lower() for m in msgs), msgs
        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert events[-1].event == "replaced"
        assert old_tid in events[-1].unrevoked_token_ids
        assert len(real_fleet_client.get("/api/v1/station-tokens").json()["items"]) == 2

        # Next replace revokes BOTH old_tid and rep1.token_id!
        p3 = _make_sparse_disk(tmp_path / "card3.raw")
        d3 = _disk_info_for_sparse(p3, serial="CARD-3")
        rep2 = writer.replace_station(
            batch,
            station_name="Revoke Fail",
            device=p3,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real_tr,
            facts_reader=lambda: [d3],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d3),
            _allow_sparse_file_for_tests=True,
        )
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [it["id"] for it in live] == [rep2.token_id]
        assert rep1.token_id != rep2.token_id
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)
        p3.unlink(missing_ok=True)

    def test_r13_offline_replace_writes_pending_warns_old_token_valid_and_enrol_finishes_both(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R13: unreachable server writes pending, warns old token valid, enrol finishes both."""
        from _provision import fleet_client, ledger, writer

        real_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Offline Replace",),
            station_name="Offline Replace",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real_tr,
        )
        old_tid = w_res.token_id
        assert old_tid is not None

        def _server_down(*_a: Any) -> tuple[int, Mapping[str, str], bytes]:
            raise fleet_client.FleetUnavailableError("connection refused")

        p2 = _make_sparse_disk(tmp_path / "card2.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-OFF-REP")
        msgs: list[str] = []
        rep_res = writer.replace_station(
            batch,
            station_name="Offline Replace",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_server_down,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2),
            progress_fn=msgs.append,
            _allow_sparse_file_for_tests=True,
        )
        assert rep_res.token_status == "pending"
        combined = "\n".join(msgs).lower()
        assert "old" in combined and "still valid" in combined, msgs
        assert "enrol" in combined, msgs
        ev_rep = ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1]
        assert ev_rep.event == "replaced"
        assert old_tid in ev_rep.unrevoked_token_ids
        # Old token is STILL valid on server.
        assert [
            it["id"] for it in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        ] == [old_tid]

        # Now server is reachable: `enrol` revokes old token AND installs fresh token on p2!
        enrol_res = writer.enrol_station(
            batch,
            station_name="Offline Replace",
            device=p2,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=real_tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [it["id"] for it in live] == [enrol_res.token_id]
        assert enrol_res.token_id != old_tid
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)


class TestReplaceRealFleetLifecyclesR14:
    """R14: PUT 409 station_already_reported vs station_name_taken vs station_retired."""

    @pytest.mark.parametrize(
        "lifecycle_case",
        ["prepared_unreported", "prepared_reported", "delivered", "reporting", "retired"],
    )
    def test_r14_replace_against_real_fleet_app_for_each_lifecycle(
        self, tmp_path: Path, real_fleet_client: TestClient, lifecycle_case: str
    ) -> None:
        """R14: replace succeeds for prepared/delivered/reporting and refuses retired."""
        from _provision import fleet_client, writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Lifecycle St",),
            station_name="Lifecycle St",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        sid = w_res.station_id
        old_tok = _read_token_from_medium(old_path)

        if lifecycle_case == "prepared_reported":
            r = real_fleet_client.post(
                "/api/v1/reports",
                json=_make_station_report(sid, station_name="Lifecycle St"),
                headers={"Authorization": f"Bearer {old_tok}"},
            )
            assert r.status_code == 204, r.text
        elif lifecycle_case == "delivered":
            p = real_fleet_client.patch(
                f"/api/v1/stations/{sid}",
                json={"lifecycle": "delivered"},
                headers={"X-Silvasonic-Csrf": "1"},
            )
            assert p.status_code == 200, p.text
        elif lifecycle_case == "reporting":
            p = real_fleet_client.patch(
                f"/api/v1/stations/{sid}",
                json={"lifecycle": "delivered"},
                headers={"X-Silvasonic-Csrf": "1"},
            )
            assert p.status_code == 200, p.text
            r = real_fleet_client.post(
                "/api/v1/reports",
                json=_make_station_report(sid, station_name="Lifecycle St"),
                headers={"Authorization": f"Bearer {old_tok}"},
            )
            assert r.status_code == 204, r.text
            st = real_fleet_client.get(f"/api/v1/stations/{sid}").json()
            assert st["lifecycle"] == "reporting"
        elif lifecycle_case == "retired":
            p = real_fleet_client.patch(
                f"/api/v1/stations/{sid}",
                json={"lifecycle": "retired"},
                headers={"X-Silvasonic-Csrf": "1"},
            )
            assert p.status_code == 200, p.text

        new_path = _make_sparse_disk(tmp_path / "new.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-LC-2")
        before = _sparse_disk_fingerprint(new_path)

        if lifecycle_case == "retired":
            with pytest.raises(fleet_client.FleetConflictError, match="retired") as exc_info:
                writer.replace_station(
                    batch,
                    station_name="Lifecycle St",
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
            assert exc_info.value.code == "station_retired"
            assert _sparse_disk_fingerprint(new_path) == before
            assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        else:
            rep = writer.replace_station(
                batch,
                station_name="Lifecycle St",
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
            assert rep.station_id == sid
            assert rep.token_status == "minted"
            live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
            assert [it["id"] for it in live] == [rep.token_id]
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_r14_name_taken_by_another_station_is_still_a_conflict(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R14: replace distinguishes 409 station_name_taken from station_already_reported."""
        from _provision import fleet_client, writer

        # Write station offline so server does not know its station_id.
        built, cache, batch, sec, old_path, _old_disk, _w_res = _write_offline_medium(
            tmp_path, station_names=("Clashing Name",), station_name="Clashing Name"
        )
        # Register a DIFFERENT station_id with the same name on the server.
        other_sid = str(uuid.uuid4())
        resp = real_fleet_client.put(
            f"/api/v1/stations/{other_sid}",
            json={"name": "Clashing Name", "group": "field-north"},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert resp.status_code == 201

        new_path = _make_sparse_disk(tmp_path / "new.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-CLASH")
        before = _sparse_disk_fingerprint(new_path)

        with pytest.raises(fleet_client.FleetConflictError) as exc_info:
            writer.replace_station(
                batch,
                station_name="Clashing Name",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.code == "station_name_taken"
        assert _sparse_disk_fingerprint(new_path) == before
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReplaceTargetMediumAndKnownHostsR15R16:
    """R15: own station-id accepted without --wipe via serial; other needs --wipe. R16."""

    @pytest.mark.parametrize("has_recordings", [True, False])
    def test_r15_own_old_card_accepted_without_wipe_only_with_serial_and_recordings_notice(
        self, tmp_path: Path, real_fleet_client: TestClient, has_recordings: bool
    ) -> None:
        """R15: station's own card needs typed serial without --wipe; prompt notes recordings."""
        from _provision import disks, writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Reuse Own Card",),
            station_name="Reuse Own Card",
            serial="OWN-SER-77",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            add_recording=has_recordings,
        )
        before = _sparse_disk_fingerprint(old_path)

        # Answering "y" (instead of disk serial) MUST refuse without touching disk!
        prompts: list[str] = []

        def _say_yes(p: str) -> str:
            prompts.append(p)
            return "y"

        with pytest.raises(disks.DiskRefusalError):
            writer.replace_station(
                batch,
                station_name="Reuse Own Card",
                device=old_path,
                wipe=False,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [old_disk],
                confirm_fn=_say_yes,
                child_runner=_write_child_for(old_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(old_path) == before
        assert len(prompts) == 1
        p_low = prompts[0].lower()
        assert "OWN-SER-77" in prompts[0]
        assert "lost" in p_low, prompts[0]
        if has_recordings:
            assert "recordings found" in p_low or "recordings present" in p_low, prompts[0]
        else:
            assert "no recordings" in p_low, prompts[0]

        # Typing the exact serial accepts WITHOUT --wipe!
        rep = writer.replace_station(
            batch,
            station_name="Reuse Own Card",
            device=old_path,
            wipe=False,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [old_disk],
            confirm_fn=lambda _p: "OWN-SER-77",
            child_runner=_write_child_for(old_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.station_id == w_res.station_id
        assert rep.gpt_guid != w_res.gpt_guid
        old_path.unlink(missing_ok=True)

    def test_r15_another_stations_card_still_requires_wipe(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R15: another station's medium is still refused without --wipe during replace."""
        from _provision import disks, writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, card_a_path, _disk_a, _res_a = _write_offline_medium(
            tmp_path,
            station_names=("Station A", "Station B"),
            station_name="Station A",
            serial="CARD-A",
            disk_name="card_a.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        card_b_path = _make_sparse_disk(tmp_path / "card_b.raw")
        disk_b = _disk_info_for_sparse(card_b_path, serial="CARD-B")
        writer.write_station(
            batch,
            station_name="Station B",
            device=card_b_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk_b],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(disk_b),
            _allow_sparse_file_for_tests=True,
        )
        before_b = _sparse_disk_fingerprint(card_b_path)

        # Without --wipe, replacing Station A onto Station B's card MUST be refused!
        with pytest.raises(disks.DiskRefusalError, match="--wipe"):
            writer.replace_station(
                batch,
                station_name="Station A",
                device=card_b_path,
                wipe=False,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk_b],
                confirm_fn=lambda _p: pytest.fail("must not prompt without --wipe"),
                child_runner=_write_child_for(disk_b),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(card_b_path) == before_b

        # With --wipe + typing CARD-B, it succeeds.
        rep = writer.replace_station(
            batch,
            station_name="Station A",
            device=card_b_path,
            wipe=True,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk_b],
            confirm_fn=lambda _p: "CARD-B",
            child_runner=_write_child_for(disk_b),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.station_name == "Station A"
        card_a_path.unlink(missing_ok=True)
        card_b_path.unlink(missing_ok=True)

    def test_r16_prints_known_hosts_replacement_lines_and_records_old_and_new_medium(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R16: replace returns known_hosts replacement lines and records old+new medium."""
        from _provision import ledger, writer
        from silvasonic_layout import table

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Known Hosts St",),
            station_name="Known Hosts St",
            serial="OLD-KH-1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_kh.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-KH-2")

        rep = writer.replace_station(
            batch,
            station_name="Known Hosts St",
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

        # Verify known_hosts lines match the exact .pub host keys written onto new_path!
        assert rep.known_hosts_remove_command == f"ssh-keygen -R {rep.host}"
        assert len(rep.known_hosts_lines) == 3
        new_parsed = table.parse_gpt(new_path)
        new_data_off = next(p for p in new_parsed.partitions if p.label == "data").start_lba * 512
        expected_lines: set[str] = set()
        for algo in ("ed25519", "ecdsa", "rsa"):
            pub = (
                _debugfs_cat(new_path, new_data_off, f"/host/ssh/ssh_host_{algo}_key.pub")
                .decode("utf-8")
                .strip()
            )
            parts = pub.split()
            expected_lines.add(f"{rep.host} {parts[0]} {parts[1]}")
        assert set(rep.known_hosts_lines) == expected_lines

        # Verify JSON output also includes known_hosts_lines & previous_medium.
        as_dict = rep.to_dict()
        assert json.loads(json.dumps(as_dict))["known_hosts_lines"] == list(rep.known_hosts_lines)

        # Verify ledger `replaced` event carries BOTH old (`previous_medium`) and new (`medium`).
        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert events[-1].event == "replaced"
        assert events[-1].previous_medium is not None
        assert events[-1].previous_medium.serial == "OLD-KH-1"
        assert events[-1].previous_medium.gpt_guid == w_res.gpt_guid
        assert events[-1].medium is not None
        assert events[-1].medium.serial == "NEW-KH-2"
        assert events[-1].medium.gpt_guid == rep.gpt_guid
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview1FindingF1FailedReplaceNeverOpensPlainWrite:
    """F1 (high): after a failed or refused replace, plain write never takes the station over."""

    @pytest.mark.parametrize("fail_point", ["before_clear_table", "after_bootsel"])
    def test_f1_failed_or_refused_replace_never_lets_plain_write_take_station_over(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        fail_point: str,
    ) -> None:
        """F1: auto-pick write picks the next unwritten station; explicit write & enrol refuse."""
        import provision as prov_cli
        from _provision import disks, ledger, writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Rep One", "Next Two"),
            station_name="Rep One",
            serial="FIELD-1",
            disk_name="field1.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        # 1. Start a replace of Rep One that fails either as a pre-write refusal or mid-write.
        bad_path = _make_sparse_disk(tmp_path / f"bad_{fail_point}.raw")
        bad_disk = _disk_info_for_sparse(bad_path, serial="BAD-REP-1")

        def _fail_hook(point: str) -> None:
            if point == fail_point:
                if fail_point == "before_clear_table":
                    raise disks.DiskRefusalError(disks.RULE_PRE_WRITE, "busy reader before clear")
                raise RuntimeError("power cut during bootsel")

        expected_exc = (
            disks.DiskRefusalError if fail_point == "before_clear_table" else RuntimeError
        )
        with pytest.raises(expected_exc):
            writer.replace_station(
                batch,
                station_name="Rep One",
                device=bad_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [bad_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(bad_disk, _step_hook=_fail_hook),
                _allow_sparse_file_for_tests=True,
            )

        evs_after_fail = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert [e.event for e in evs_after_fail if e.name == "Rep One"] == [
            "started",
            "written",
            "started",
        ]
        # Field medium's token MUST still be live after failed replace.
        toks = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks] == [old_token_id]

        # 2. Plain `write` (auto-pick) MUST pick "Next Two", NOT "Rep One", keeping Rep One's
        #    field token live throughout the write!
        next_path = _make_sparse_disk(tmp_path / f"next_{fail_point}.raw")
        next_disk = _disk_info_for_sparse(next_path, serial="NEXT-2")
        rep_one_live_mid_write: list[bool] = []

        def _spy_mid_write(point: str) -> None:
            if point == "after_bootsel":
                live_ids = {
                    t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                }
                rep_one_live_mid_write.append(old_token_id in live_ids)

        next_res = writer.write_station(
            batch,
            device=next_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [next_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(next_disk, _step_hook=_spy_mid_write),
            _allow_sparse_file_for_tests=True,
        )
        assert next_res.station_name == "Next Two"
        assert rep_one_live_mid_write == [True]
        live_ids_after = {
            t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        }
        assert old_token_id in live_ids_after

        # 3. Explicit `write --station "Rep One"` MUST be refused as already written (not resumed).
        with pytest.raises(ledger.LedgerError, match=r"already written"):
            writer.write_station(
                batch,
                station_name="Rep One",
                device=bad_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [bad_disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt for already-written station"),
                child_runner=_write_child_for(bad_disk),
                _allow_sparse_file_for_tests=True,
            )

        # 4. `enrol --station "Rep One"`: after a mid-write failed replace it must refuse naming
        #    `replace`, not `write`; after a pre-write refused replace (L1) the untouched medium
        #    is inspected and refused because it already holds its fleet token.
        if fail_point == "after_bootsel":
            with pytest.raises(ledger.LedgerError) as enrol_exc:
                writer.enrol_station(
                    batch,
                    station_name="Rep One",
                    device=old_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [_old_disk],
                    confirm_fn=lambda _p: pytest.fail("must not prompt for unfinished replacement"),
                    _allow_sparse_file_for_tests=True,
                )
            enrol_msg = str(enrol_exc.value).lower()
            assert "replace" in enrol_msg, enrol_msg
            assert "retry 'write'" not in enrol_msg, enrol_msg
        else:
            with pytest.raises(disks.DiskRefusalError, match="already has a fleet token"):
                writer.enrol_station(
                    batch,
                    station_name="Rep One",
                    device=old_path,
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [_old_disk],
                    confirm_fn=lambda _p: pytest.fail("must not prompt for already-enrolled disk"),
                    _allow_sparse_file_for_tests=True,
                )

        # 5. `provision.py check` succeeds in this state.
        rc_check = prov_cli.main(
            [
                "check",
                str(batch),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache),
            ]
        )
        assert rc_check == 0

        # 6. Resuming with `replace --station "Rep One"` succeeds cleanly.
        good_path = _make_sparse_disk(tmp_path / f"good_{fail_point}.raw")
        good_disk = _disk_info_for_sparse(good_path, serial="GOOD-REP-2")
        rep_res = writer.replace_station(
            batch,
            station_name="Rep One",
            device=good_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [good_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(good_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep_res.station_id == w_res.station_id
        assert rep_res.previous_medium is not None
        assert rep_res.previous_medium["serial"] == "FIELD-1"
        assert len(rep_res.known_hosts_lines) == 3
        rep_events = [
            e
            for e in ledger.read_ledger(ledger.ledger_path_for_batch(batch))
            if e.name == "Rep One"
        ]
        assert rep_events[-1].event == "replaced"

        for p in (old_path, bad_path, next_path, good_path):
            p.unlink(missing_ok=True)


class TestReview1FindingF2EnrolSettlesUnrevokedTokens:
    """F2 (medium): enrol settles unrevoked_token_ids left by a replace whose revocation failed."""

    def test_f2_enrol_settles_unrevoked_tokens_after_replace_revocation_failure(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """F2: enrol settles unrevoked older tokens left after a failed replace revocation."""
        from _provision import disks, ledger, writer
        from silvasonic_layout import table

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Settle Me",),
            station_name="Settle Me",
            serial="OLD-F2-1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        old_parsed = table.parse_gpt(old_path)
        old_data_off = next(p for p in old_parsed.partitions if p.label == "data").start_lba * 512
        old_token_secret = (
            _debugfs_cat(old_path, old_data_off, "/identity/credentials/fleet-token")
            .decode("ascii")
            .strip()
        )

        # Replace while DELETE of the older token fails with 503.
        def _fail_delete(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "DELETE" and f"/station-tokens/{old_token_id}" in url:
                return 503, {"content-type": "application/json"}, b'{"detail":"busy"}'
            return base_tr(method, url, headers, body, timeout_s)

        new_path = _make_sparse_disk(tmp_path / "new_f2.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-F2-2")
        rep = writer.replace_station(
            batch,
            station_name="Settle Me",
            device=new_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_delete,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.token_id is not None
        assert old_token_id in rep.unrevoked_token_ids
        assert len(real_fleet_client.get("/api/v1/station-tokens").json()["items"]) == 2

        # Run `enrol` on the replacement medium (as instructed by the warning and guide).
        enrol_res = writer.enrol_station(
            batch,
            station_name="Settle Me",
            device=new_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.station_id == w_res.station_id
        assert enrol_res.token_status == "minted"

        # Exactly ONE live token remains on the server: the replacement medium's token.
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(toks_final) == 1
        assert toks_final[0]["id"] == enrol_res.token_id

        new_parsed = table.parse_gpt(new_path)
        new_data_off = next(p for p in new_parsed.partitions if p.label == "data").start_lba * 512
        new_token_secret = (
            _debugfs_cat(new_path, new_data_off, "/identity/credentials/fleet-token")
            .decode("ascii")
            .strip()
        )
        assert (
            real_fleet_client.post(
                "/api/v1/reports",
                json=_make_station_report(w_res.station_id, station_name="Settle Me"),
                headers={"Authorization": f"Bearer {old_token_secret}"},
            ).status_code
            == 401
        )
        assert (
            real_fleet_client.post(
                "/api/v1/reports",
                json=_make_station_report(w_res.station_id, station_name="Settle Me"),
                headers={"Authorization": f"Bearer {new_token_secret}"},
            ).status_code
            == 204
        )

        # Ledger ends with `enrolled` and no unrevoked tokens; another enrol is now refused.
        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs[-1].event == "enrolled"
        assert evs[-1].unrevoked_token_ids == ()
        with pytest.raises(disks.DiskRefusalError, match="already has a fleet token"):
            writer.enrol_station(
                batch,
                station_name="Settle Me",
                device=new_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: pytest.fail("must refuse once settled"),
                enrol_child_runner=_enrol_child_for(new_disk),
                _allow_sparse_file_for_tests=True,
            )

        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview2FindingM1EnrolRefusesOldCardAfterOfflineReplace:
    """M1 (medium): after offline replace, enrol refuses the old card and only enrols the new."""

    def test_m1_enrol_refuses_old_card_after_offline_replace_and_accepts_new_card(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """M1: offline replace + enrol given the old card refuses without modifying or revoking."""
        from _provision import disks, fleet_client, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Two Cards",),
            station_name="Two Cards",
            serial="READER-SAME",
            disk_name="old_card.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        def _offline(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            raise fleet_client.FleetUnavailableError("offline", reason_kind="unreachable")

        new_path = _make_sparse_disk(tmp_path / "new_card.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="READER-SAME")
        rep = writer.replace_station(
            batch,
            station_name="Two Cards",
            device=new_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_offline,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.token_status == "pending"
        assert rep.gpt_guid != w_res.gpt_guid

        old_before = _sparse_disk_fingerprint(old_path)

        # Operator accidentally inserts the OLD card -> enrol MUST refuse before prompting,
        # leaving the old card untouched and its server token valid.
        with pytest.raises(disks.DiskRefusalError, match=r"GPT GUID|old card|another medium"):
            writer.enrol_station(
                batch,
                station_name="Two Cards",
                device=old_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [old_disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt for old card"),
                enrol_child_runner=_enrol_child_for(old_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(old_path) == old_before
        toks_still = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_still] == [old_token_id]
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "replaced"

        # Now operator inserts the NEW replacement card -> enrol succeeds cleanly!
        enrol_res = writer.enrol_station(
            batch,
            station_name="Two Cards",
            device=new_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.gpt_guid == rep.gpt_guid
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_final] == [enrol_res.token_id]
        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs[-1].event == "enrolled"
        assert evs[-1].medium is not None and evs[-1].medium.gpt_guid == rep.gpt_guid

        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_m1_enrol_fast_path_also_refuses_old_card_after_failed_replace_revocation(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """M1 + F2: enrol settling unrevoked tokens also refuses the old card by GPT GUID."""
        from _provision import disks, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Fast Old",),
            station_name="Fast Old",
            serial="READER-SAME",
            disk_name="old_fast.raw",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        def _fail_delete(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "DELETE" and f"/station-tokens/{old_token_id}" in url:
                return 503, {"content-type": "application/json"}, b'{"detail":"busy"}'
            return base_tr(method, url, headers, body, timeout_s)

        new_path = _make_sparse_disk(tmp_path / "new_fast.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="READER-SAME")
        rep = writer.replace_station(
            batch,
            station_name="Fast Old",
            device=new_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_delete,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert old_token_id in rep.unrevoked_token_ids

        # Passing the OLD card to enrol MUST be refused (wrong GPT GUID).
        with pytest.raises(disks.DiskRefusalError, match=r"GPT GUID|old card|another medium"):
            writer.enrol_station(
                batch,
                station_name="Fast Old",
                device=old_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [old_disk],
                confirm_fn=lambda _p: pytest.fail("must refuse old card on settle path"),
                enrol_child_runner=_enrol_child_for(old_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "replaced"

        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview2FindingL1RefusedReplaceAllowsEnrol:
    """L1 (low): a refused replace (no byte modified) leaves the pending medium enrollable."""

    def test_l1_refused_replace_still_allows_enrol_of_pending_medium(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L1 (review 2, probe q2): offline medium remains enrollable after a refused replace."""
        from _provision import disks, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, orig_path, orig_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Refused Rep",),
            station_name="Refused Rep",
            serial="ORIG-L1-1",
            disk_name="orig_l1.raw",
        )
        assert w_res.token_status == "pending"

        bad_path = _make_sparse_disk(tmp_path / "bad_l1.raw")
        bad_disk = _disk_info_for_sparse(bad_path, serial="BAD-L1-2")

        def _refuse_before_clear(point: str) -> None:
            if point == "before_clear_table":
                raise disks.DiskRefusalError(disks.RULE_PRE_WRITE, "busy reader before clear")

        with pytest.raises(disks.DiskRefusalError):
            writer.replace_station(
                batch,
                station_name="Refused Rep",
                device=bad_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [bad_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(bad_disk, _step_hook=_refuse_before_clear),
                _allow_sparse_file_for_tests=True,
            )

        # Even if an operator declines a subsequent replace retry before started (L3),
        # the refused mark must persist and enrol MUST succeed on the untouched original medium!
        with pytest.raises(writer.WriteAbortedError):
            writer.replace_station(
                batch,
                station_name="Refused Rep",
                device=bad_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [bad_disk],
                confirm_fn=lambda _p: "n",
                child_runner=_write_child_for(bad_disk),
                _allow_sparse_file_for_tests=True,
            )

        enrol_res = writer.enrol_station(
            batch,
            station_name="Refused Rep",
            device=orig_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [orig_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(orig_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.station_id == w_res.station_id
        assert enrol_res.gpt_guid == w_res.gpt_guid
        toks = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks] == [enrol_res.token_id]
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"

        orig_path.unlink(missing_ok=True)
        bad_path.unlink(missing_ok=True)

    def test_l2_replace_with_wipe_accepts_own_old_card_with_typed_serial(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L2 (review 2, probe q1): replace --wipe on own old card accepts the typed serial."""
        from _provision import writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Wipe Own",),
            station_name="Wipe Own",
            serial="OWN-WIPE-42",
            disk_name="own_wipe.raw",
            add_recording=True,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        prompts: list[str] = []

        def _confirm(prompt: str) -> str:
            prompts.append(prompt)
            return "OWN-WIPE-42"

        rep = writer.replace_station(
            batch,
            station_name="Wipe Own",
            device=old_path,
            wipe=True,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [old_disk],
            confirm_fn=_confirm,
            child_runner=_write_child_for(old_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.station_id == w_res.station_id
        assert rep.gpt_guid != w_res.gpt_guid
        assert len(prompts) == 1
        assert "OWN-WIPE-42" in prompts[0]
        assert "recordings found" in prompts[0].lower()
        old_path.unlink(missing_ok=True)


class TestReview3FindingM1EnrolRefusesOldCardWithoutFleetEnv:
    """M1 (review 3, probe s9): enrol refuses an offline-written old card after replace."""

    @pytest.mark.parametrize("replace_online", [True, False])
    def test_m1_enrol_refuses_tokenless_old_card_after_online_or_offline_replace(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        replace_online: bool,
    ) -> None:
        """M1: card A offline + card B replaced -> enrol on card A refuses, leaving B intact."""
        from _provision import disks, fleet_client, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)

        def _offline(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            raise fleet_client.FleetUnavailableError("offline", reason_kind="unreachable")

        # Card A written offline (no fleet.env, token: pending).
        built, cache, batch, sec, card_a_path, disk_a, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Old Pending",),
            station_name="Old Pending",
            serial="READER-SAME",
            disk_name="card_a.raw",
        )
        assert w_res.token_status == "pending"

        # Card B written via replace (either online -> minted, or offline -> pending).
        card_b_path = _make_sparse_disk(tmp_path / "card_b.raw")
        disk_b = _disk_info_for_sparse(card_b_path, serial="READER-SAME")
        rep = writer.replace_station(
            batch,
            station_name="Old Pending",
            device=card_b_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr if replace_online else _offline,
            facts_reader=lambda: [disk_b],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(disk_b),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.gpt_guid != w_res.gpt_guid

        before_a = _sparse_disk_fingerprint(card_a_path)
        tokens_before = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        if replace_online:
            assert len(tokens_before) == 1
            assert tokens_before[0]["id"] == rep.token_id
        else:
            assert tokens_before == []

        # Running `enrol` with tokenless old Card A MUST be refused before prompting:
        # Card A untouched, server token list untouched (Card B's token stays live!), ledger stays.
        with pytest.raises(disks.DiskRefusalError, match=r"GPT GUID|older|mismatched|minted"):
            writer.enrol_station(
                batch,
                station_name="Old Pending",
                device=card_a_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [disk_a],
                confirm_fn=lambda _p: pytest.fail("must not prompt for old card A"),
                enrol_child_runner=_enrol_child_for(disk_a),
                _allow_sparse_file_for_tests=True,
            )

        assert _sparse_disk_fingerprint(card_a_path) == before_a
        tokens_after = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert tokens_after == tokens_before
        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs[-1].event == "replaced"
        assert evs[-1].medium is not None and evs[-1].medium.gpt_guid == rep.gpt_guid

        # When replace was offline, enrolling Card B afterwards still succeeds cleanly.
        if not replace_online:
            res_b = writer.enrol_station(
                batch,
                station_name="Old Pending",
                device=card_b_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [disk_b],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk_b),
                _allow_sparse_file_for_tests=True,
            )
            assert res_b.gpt_guid == rep.gpt_guid
            assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"

        card_a_path.unlink(missing_ok=True)
        card_b_path.unlink(missing_ok=True)


class TestReview3FindingL1ReplacePostReadbackFailure:
    """L1 (review 3, probes s1/s2): post-readback failure in replace never revokes the new token."""

    def test_l1_replace_ledger_error_after_readback_keeps_new_token_live(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """L1 (probe s1): LedgerError at record_replaced leaves the finished medium's token live."""
        from _provision import ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Ledger Fail",),
            station_name="Ledger Fail",
            serial="OLD-S1-1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        new_path = _make_sparse_disk(tmp_path / "new_s1.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-S1-2")

        def _fail_record(*_a: Any, **_k: Any) -> Any:
            raise ledger.LedgerError("disk full appending replaced event")

        monkeypatch.setattr(ledger, "record_replaced", _fail_record)
        with pytest.raises(ledger.LedgerError, match="disk full"):
            writer.replace_station(
                batch,
                station_name="Ledger Fail",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=base_tr,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk),
                _allow_sparse_file_for_tests=True,
            )

        # Old token was revoked; the finished replacement medium's NEW token MUST STILL BE LIVE!
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live) == 1, f"new token on finished medium was revoked: {live}"
        assert live[0]["id"] != old_token_id
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_l1_replace_ctrl_c_during_revocation_keeps_new_token_and_records_unrevoked(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L1 (probe s2): Ctrl-C during old-token revocation keeps new token and records pending."""
        from _provision import ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Revoke CtrlC",),
            station_name="Revoke CtrlC",
            serial="OLD-S2-1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        old_token_id = w_res.token_id
        assert old_token_id is not None

        def _ctrl_c_on_delete(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "DELETE" and f"/station-tokens/{old_token_id}" in url:
                raise KeyboardInterrupt("operator Ctrl-C while revoking old token")
            return base_tr(method, url, headers, body, timeout_s)

        new_path = _make_sparse_disk(tmp_path / "new_s2.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-S2-2")
        with pytest.raises(KeyboardInterrupt):
            writer.replace_station(
                batch,
                station_name="Revoke CtrlC",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_ctrl_c_on_delete,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk),
                _allow_sparse_file_for_tests=True,
            )

        # New token on the finished replacement medium MUST remain live (not revoked!).
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        live_ids = {t["id"] for t in live}
        assert len(live_ids) == 2
        assert old_token_id in live_ids

        # Ledger MUST record `replaced` with `old_token_id` in `unrevoked_token_ids` so `enrol`
        # settles it cleanly on the new card!
        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs[-1].event == "replaced"
        assert old_token_id in evs[-1].unrevoked_token_ids

        enrol_res = writer.enrol_station(
            batch,
            station_name="Revoke CtrlC",
            device=new_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(new_disk),
            _allow_sparse_file_for_tests=True,
        )
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_final] == [enrol_res.token_id]
        assert enrol_res.token_id != old_token_id
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview4FindingL7RefusalAfterWriteMarker:
    """Review 4 L7: after CHILD_WRITE_STARTED_MARKER, every failure is an interrupted write."""

    def test_l7_child_refusal_json_after_marker_is_write_error(self, tmp_path: Path) -> None:
        """L7 (child_refusal_after_marker): refusal JSON after marker raises WriteError."""
        import subprocess

        from _provision import writer, writer_child

        def _runner(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(
                cmd,
                1,
                b'{"refusal_rule":"node_type","detail":"device inode changed at open"}\n',
                (writer_child.CHILD_WRITE_STARTED_MARKER + "\n").encode("utf-8"),
            )

        with pytest.raises(writer.WriteError, match="failed"):
            writer.run_sudo_writer_child(tmp_path / "plan.json", runner=_runner)

    def test_l7_refusal_after_clear_table_is_interrupted_not_refused(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """L7 (probe p5): DiskRefusalError after table clear is NOT marked refused in claims."""
        from _provision import disks, ledger, writer, writer_child

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, _w = _write_offline_medium(
            tmp_path,
            station_names=("Refusal After",),
            station_name="Refusal After",
            serial="OLD-L7",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_l7.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-L7")

        def _hook(point: str) -> None:
            if point == "after_bootsel":
                raise disks.DiskRefusalError(disks.RULE_NODE_TYPE, "device inode changed at open")

        with pytest.raises((writer.WriteError, writer_child.WriterChildError)):
            writer.replace_station(
                batch,
                station_name="Refusal After",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk, _step_hook=_hook),
                _allow_sparse_file_for_tests=True,
            )

        claims_path = ledger._claims_path_for_ledger(ledger.ledger_path_for_batch(batch))
        claims = json.loads(claims_path.read_text(encoding="utf-8"))
        assert not claims.get("Refusal After", {}).get("refused_started_attempt_ids"), claims
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview4FindingL1AndL2OrphanTokens:
    """Review 4 L1 & L2: orphan new tokens are revoked or loudly named + recorded in ledger."""

    @pytest.mark.parametrize("point", ["before_clear_table", "after_bootsel"])
    def test_l1_replace_failed_revocation_of_new_token_is_named_and_in_ledger(
        self, tmp_path: Path, real_fleet_client: TestClient, point: str
    ) -> None:
        """L1 (probe p1): failed revocation of new token names station, token ID, cmd + ledger."""
        from _provision import disks, fleet_client, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)

        def _fail_delete(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise fleet_client.FleetUnavailableError("lost", reason_kind="unreachable")
            return base_tr(m, u, h, b, t)

        built, cache, batch, sec, old_path, _od, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Orphan Rep",),
            station_name="Orphan Rep",
            serial="OLD-P1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_p1.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-P1")
        msgs: list[str] = []

        def _boom(pt: str) -> None:
            if pt == point:
                raise RuntimeError("boom")

        with pytest.raises((RuntimeError, disks.DiskRefusalError)) as exc_info:
            writer.replace_station(
                batch,
                station_name="Orphan Rep",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_fail_delete,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk, _step_hook=_boom),
                progress_fn=msgs.append,
                _allow_sparse_file_for_tests=True,
            )

        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        new_toks = [tid for tid in live if tid != w_res.token_id]
        assert len(new_toks) == 1
        orphan_tid = new_toks[0]
        combined = "\n".join([*msgs, str(exc_info.value)])
        assert "Orphan Rep" in combined, combined
        assert orphan_tid in combined, combined
        assert "replace" in combined.lower() or "enrol" in combined.lower(), combined
        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert any(
            ev.token_id == orphan_tid or orphan_tid in ev.unrevoked_token_ids for ev in evs
        ), evs
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("exc_kind", ["ledger", "ctrlc"])
    def test_l2_failure_recording_started_revokes_minted_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        exc_kind: str,
    ) -> None:
        """L2 (probe p3): failure recording `started` revokes freshly minted token."""
        from _provision import ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Started Fail",),
            station_name="Started Fail",
            serial="OLD-P3",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_p3.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-P3")

        def _bad_started(*_a: Any, **_k: Any) -> Any:
            if exc_kind == "ledger":
                raise ledger.LedgerError("No space left on device")
            raise KeyboardInterrupt("Ctrl-C during ledger started")

        expected_exc = ledger.LedgerError if exc_kind == "ledger" else KeyboardInterrupt
        with monkeypatch.context() as mp:
            mp.setattr(ledger, "record_write_started", _bad_started)
            with pytest.raises(expected_exc):
                writer.replace_station(
                    batch,
                    station_name="Started Fail",
                    device=new_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=base_tr,
                    facts_reader=lambda: [new_disk],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(new_disk),
                    _allow_sparse_file_for_tests=True,
                )

        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [w_res.token_id], f"freshly minted token left live: {live}"
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview4FindingL3PostReadbackMessages:
    """Review 4 L3: once read-back succeeds, Ctrl-C and LedgerError say medium is finished."""

    def test_l3_cli_ctrl_c_after_replace_readback_says_finished_and_what_is_open(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L3 (probe p6): Ctrl-C during post-readback DELETE never says medium may be incomplete."""
        import provision as cli
        from _provision import writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, _w = _write_offline_medium(
            tmp_path,
            station_names=("Finished CtrlC",),
            station_name="Finished CtrlC",
            serial="OLD-P6",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_p6.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-P6")

        def _ctrlc_delete(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise KeyboardInterrupt("Ctrl-C during old token revocation")
            return base_tr(m, u, h, b, t)

        real_replace = writer.replace_station

        def _patched(*_a: Any, **_k: Any) -> Any:
            return real_replace(
                batch,
                station_name="Finished CtrlC",
                device=new_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_ctrlc_delete,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(new_disk),
                _allow_sparse_file_for_tests=True,
            )

        with monkeypatch.context() as mp:
            mp.setattr(writer, "replace_station", _patched)
            rc = cli.main(["replace", str(batch), "--station", "Finished CtrlC"])

        err = capsys.readouterr().err
        assert rc == 130
        assert "incomplete" not in err.lower(), err
        assert "finished" in err.lower() and "verified" in err.lower(), err
        assert "enrol" in err.lower() or "revok" in err.lower(), err
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_l3_replace_ledger_error_after_readback_says_finished_and_ledger_open(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """L3 (probe p7): LedgerError after read-back states medium is finished & verified."""
        from _provision import ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, _w = _write_offline_medium(
            tmp_path,
            station_names=("Finished Ledger",),
            station_name="Finished Ledger",
            serial="OLD-P7",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        new_path = _make_sparse_disk(tmp_path / "new_p7.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-P7")
        msgs: list[str] = []

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise ledger.LedgerError("No space left on device")

        with monkeypatch.context() as mp:
            mp.setattr(ledger, "record_replaced", _boom)
            with pytest.raises(ledger.LedgerError) as exc_info:
                writer.replace_station(
                    batch,
                    station_name="Finished Ledger",
                    device=new_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=base_tr,
                    facts_reader=lambda: [new_disk],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(new_disk),
                    progress_fn=msgs.append,
                    _allow_sparse_file_for_tests=True,
                )

        combined = "\n".join([*msgs, str(exc_info.value)])
        assert "finished" in combined.lower() and "verified" in combined.lower(), combined
        assert "ledger" in combined.lower() and "no space left" in combined.lower(), combined
        assert "incomplete" not in combined.lower(), combined
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)


class TestReview4FindingL4AndL5RecoveryFlows:
    """Review 4 L4 (probe q2) & L5 (probe q1): lost written-line replace and old-card enrol."""

    def test_l4_reported_started_only_station_refuses_write_naming_replace_and_accepts_replace(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """L4 (probe q2): reported started-only station refuses write->replace, allows replace."""
        from _provision import fleet_client, ledger, writer

        from tests.unit.test_provision_write import _setup_batch_and_cache

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Lost Written",))
        p1 = _make_sparse_disk(tmp_path / "m1.raw")
        d1 = _disk_info_for_sparse(p1, serial="M1-Q2")

        with monkeypatch.context() as mp:
            mp.setattr(
                ledger,
                "record_write_completed",
                lambda *_a, **_k: (_ for _ in ()).throw(ledger.LedgerError("No space")),
            )
            with pytest.raises(ledger.LedgerError):
                writer.write_station(
                    batch,
                    station_name="Lost Written",
                    device=p1,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=tr,
                    facts_reader=lambda: [d1],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(d1),
                    _allow_sparse_file_for_tests=True,
                )

        evs_before = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs_before[-1].event == "started"
        station_id = evs_before[-1].station_id

        p2 = _make_sparse_disk(tmp_path / "m2.raw")
        d2 = _disk_info_for_sparse(p2, serial="M2-Q2")

        # 1. BEFORE the station has reported, `replace` MUST stay refused and name `write`.
        with pytest.raises(ledger.LedgerError, match=r"write"):
            writer.replace_station(
                batch,
                station_name="Lost Written",
                device=p2,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: pytest.fail("must not prompt before station has reported"),
                child_runner=_write_child_for(d2),
                _allow_sparse_file_for_tests=True,
            )

        # 2. The finished card M1 boots and reports to the fleet server.
        rep_resp = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(station_id, station_name="Lost Written"),
            headers={"Authorization": "Bearer " + _read_token_from_medium(p1)},
        )
        assert rep_resp.status_code == 204

        # 3. `write` MUST stay refused and name `replace`.
        with pytest.raises(fleet_client.FleetConflictError) as write_exc:
            writer.write_station(
                batch,
                station_name="Lost Written",
                device=p2,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d2),
                _allow_sparse_file_for_tests=True,
            )
        assert write_exc.value.code == "station_already_reported"
        assert "replace" in str(write_exc.value).lower(), str(write_exc.value)

        # 4. `replace` MUST now accept the reported station, keep station_id, leave 1 token.
        rep_res = writer.replace_station(
            batch,
            station_name="Lost Written",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        assert rep_res.station_id == station_id
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [rep_res.token_id]
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "replaced"
        p1.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    @pytest.mark.parametrize("online", [False, True])
    @pytest.mark.parametrize("sigkill_before_child", [False, True])
    def test_l5_failed_replace_allows_enrol_of_intact_old_card_with_abandon_notice(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        online: bool,
        sigkill_before_child: bool,
    ) -> None:
        """L5 (probe q1): after failed/killed replace, enrol accepts intact old card A."""
        from _provision import disks, fleet_client, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)

        def _offline(*_a: Any, **_k: Any) -> tuple[int, Mapping[str, str], bytes]:
            raise fleet_client.FleetUnavailableError("down", reason_kind="unreachable")

        built, cache, batch, sec, a_path, a_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Intact Old",),
            station_name="Intact Old",
            serial="CARD-A-Q1",
            disk_name="a.raw",
        )
        b_path = _make_sparse_disk(tmp_path / "b.raw")
        b_disk = _disk_info_for_sparse(b_path, serial="BAD-B-Q1")

        def _boom(point: str) -> Any:
            def _h(pt: str) -> None:
                if pt == point:
                    raise RuntimeError("replace killed")

            return _h

        if sigkill_before_child:
            # Simulate SIGKILL before child: no refused mark is written to .claims.json.
            with monkeypatch.context() as mp:
                mp.setattr(ledger, "mark_started_refused", lambda *_a, **_k: None)
                with pytest.raises((RuntimeError, disks.DiskRefusalError)):
                    writer.replace_station(
                        batch,
                        station_name="Intact Old",
                        device=b_path,
                        keyring_path=built.keyring_path,
                        cache_dir=cache,
                        secret_command=[str(sec)],
                        fleet_admin_url=ADMIN_URL,
                        fleet_transport=base_tr if online else _offline,
                        facts_reader=lambda: [b_disk],
                        confirm_fn=lambda _p: "y",
                        child_runner=_write_child_for(
                            b_disk, _step_hook=_boom("before_clear_table")
                        ),
                        _allow_sparse_file_for_tests=True,
                    )
        else:
            with pytest.raises(RuntimeError, match="replace killed"):
                writer.replace_station(
                    batch,
                    station_name="Intact Old",
                    device=b_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    fleet_admin_url=ADMIN_URL,
                    fleet_transport=base_tr if online else _offline,
                    facts_reader=lambda: [b_disk],
                    confirm_fn=lambda _p: "y",
                    child_runner=_write_child_for(b_disk, _step_hook=_boom("after_bootsel")),
                    _allow_sparse_file_for_tests=True,
                )

        # Enrol of intact old card A MUST succeed, warning that the unfinished replacement
        # is given up and its medium must not be used.
        prompts: list[str] = []

        def _confirm(p: str) -> str:
            prompts.append(p)
            return "y"

        enrol_res = writer.enrol_station(
            batch,
            station_name="Intact Old",
            device=a_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [a_disk],
            confirm_fn=_confirm,
            enrol_child_runner=_enrol_child_for(a_disk),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.station_id == w_res.station_id
        assert len(prompts) == 1
        p_low = prompts[0].lower()
        assert "unfinished replacement" in p_low, prompts[0]
        assert "must not be used" in p_low, prompts[0]

        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [enrol_res.token_id]
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"
        a_path.unlink(missing_ok=True)
        b_path.unlink(missing_ok=True)


class TestReview4SurvivingFaultsReplace:
    """Review 4 mutation pins for replace post-write token listing (m04, m11)."""

    def test_m04_replace_revokes_token_created_during_write_found_only_by_post_list(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m04: replace revokes a token minted out-of-band after pre-list via post-write list."""
        from _provision import writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Mid Token",),
            station_name="Mid Token",
            serial="OLD-M04",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
        )
        p2 = _make_sparse_disk(tmp_path / "m2_m04.raw")
        d2 = _disk_info_for_sparse(p2, serial="NEW-M04")
        mid_created: list[str] = []

        def _mint_during_write(point: str) -> None:
            if point == "after_bootsel":
                resp = real_fleet_client.post(
                    "/api/v1/station-tokens",
                    json={"name": "Mid Token", "station_id": w_res.station_id},
                    headers={"X-Silvasonic-Csrf": "1"},
                )
                assert resp.status_code == 201
                mid_created.append(resp.json()["id"])

        rep = writer.replace_station(
            batch,
            station_name="Mid Token",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2, _step_hook=_mint_during_write),
            _allow_sparse_file_for_tests=True,
        )
        assert len(mid_created) == 1
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [rep.token_id]
        assert mid_created[0] not in live
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_m11_replace_interrupted_before_post_list_flags_token_may_exist_on_server(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m11: Ctrl-C during post-write token listing sets token_may_exist_on_server in ledger."""
        from _provision import ledger, writer

        base_tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _od, _w_res = _write_offline_medium(
            tmp_path,
            station_names=("List CtrlC",),
            station_name="List CtrlC",
            serial="OLD-M11",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        p2 = _make_sparse_disk(tmp_path / "m2_m11.raw")
        d2 = _disk_info_for_sparse(p2, serial="NEW-M11")
        get_count = [0]

        def _ctrlc_second_list(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "GET" and "station-tokens" in u:
                get_count[0] += 1
                if get_count[0] == 2:
                    raise KeyboardInterrupt("Ctrl-C during post-write listing")
            return base_tr(m, u, h, b, t)

        with pytest.raises(KeyboardInterrupt):
            writer.replace_station(
                batch,
                station_name="List CtrlC",
                device=p2,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_ctrlc_second_list,
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d2),
                _allow_sparse_file_for_tests=True,
            )

        ev = ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1]
        assert ev.event == "replaced"
        assert ev.token_may_exist_on_server is True  # kills m11
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)
