"""Unit tests for ``provision.py enrol`` (ADR-0057 §2.7, R7-R11)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings

from tests.unit.test_provision_disks import _create_station_gpt_disk
from tests.unit.test_provision_write import (
    PROVISION_SCRIPT,
    _asgi_transport,
    _debugfs_cat,
    _disk_info_for_sparse,
    _make_sparse_disk,
    _setup_batch_and_cache,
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


def _write_child_for(disk_obj: Any, **kw: Any) -> Any:
    from _provision import writer_child

    facts = disk_obj if callable(disk_obj) else (lambda: [disk_obj])

    def _c(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
        return writer_child.execute_write_plan(
            writer_child.load_write_plan(plan_path),
            facts_reader=facts,
            _allow_sparse_file_for_tests=True,
            **kw,
        )

    return _c


def _enrol_child_for(disk_obj: Any, **kw: Any) -> Any:
    from _provision import writer_child

    facts = disk_obj if callable(disk_obj) else (lambda: [disk_obj])

    def _c(plan_path: Path, **_k: Any) -> Any:
        return writer_child.execute_enrol_plan(
            writer_child.load_enrol_plan(plan_path),
            facts_reader=facts,
            _allow_sparse_file_for_tests=True,
            **kw,
        )

    return _c


def _snapshot_ext4_tree(
    disk_path: Path, data_off: int
) -> dict[str, tuple[str, int, int, int, str | None]]:
    """Return recursive ext4 snapshot: path -> (kind, uid, gid, mode, sha256)."""
    target = f"{disk_path}?offset={data_off}"
    entries: dict[str, tuple[str, int, int, int, str | None]] = {}
    queue: list[str] = ["/"]
    while queue:
        cur = queue.pop(0)
        proc = subprocess.run(
            ["debugfs", "-R", f'ls -p "{cur}"', target],
            capture_output=True,
            check=True,
        )
        for raw_line in proc.stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line.startswith("/"):
                continue
            parts = line.split("/")
            if len(parts) < 6:
                continue
            mode_int = int(parts[2], 8)
            uid = int(parts[3])
            gid = int(parts[4])
            name = parts[5]
            if not name or name in {".", "..", "lost+found"}:
                continue
            full = f"{cur.rstrip('/')}/{name}"
            if stat.S_ISDIR(mode_int):
                entries[full] = ("dir", uid, gid, stat.S_IMODE(mode_int), None)
                queue.append(full)
            elif stat.S_ISREG(mode_int):
                digest = hashlib.sha256(_debugfs_cat(disk_path, data_off, full)).hexdigest()
                entries[full] = ("regular", uid, gid, stat.S_IMODE(mode_int), digest)
            else:
                entries[full] = ("other", uid, gid, stat.S_IMODE(mode_int), None)
    return entries


def _write_offline_medium(
    tmp_path: Path,
    *,
    station_names: tuple[str, ...] = ("Offline One",),
    station_name: str = "Offline One",
    serial: str = "CARD-OFF-001",
    disk_name: str = "offline.raw",
    with_fleet: bool = True,
    fleet_transport: Any = None,
    fleet_admin_url: str | None = None,
    add_recording: bool = False,
) -> tuple[Any, Path, Path, Path, Path, Any, Any]:
    """Write a complete Silvasonic medium offline (token: pending); optionally add a recording."""
    from _provision import writer
    from silvasonic_layout import table

    built, cache, batch, sec = _setup_batch_and_cache(
        tmp_path, station_names=station_names, with_fleet=with_fleet
    )
    disk_path = _make_sparse_disk(tmp_path / disk_name)
    disk = _disk_info_for_sparse(disk_path, serial=serial)
    res = writer.write_station(
        batch,
        station_name=station_name,
        device=disk_path,
        keyring_path=built.keyring_path,
        cache_dir=cache,
        secret_command=[str(sec)],
        fleet_admin_url=fleet_admin_url,
        fleet_transport=fleet_transport,
        facts_reader=lambda: [disk],
        confirm_fn=lambda _p: "y",
        child_runner=_write_child_for(disk),
        _allow_sparse_file_for_tests=True,
    )
    if add_recording:
        parsed = table.parse_gpt(disk_path)
        data_part = next(p for p in parsed.partitions if p.label == "data")
        data_off = data_part.start_lba * parsed.sector_size
        target = f"{disk_path}?offset={data_off}"
        rec_src = tmp_path / "rec_sample.flac"
        rec_src.write_bytes(b"fLaC-RECORDING-SAMPLE-DO-NOT-TOUCH")
        cmds = "\n".join(
            [
                "mkdir /silvasonic/recorder",
                "mkdir /silvasonic/recorder/mic0",
                "mkdir /silvasonic/recorder/mic0/data",
                "mkdir /silvasonic/recorder/mic0/data/raw",
                f'write "{rec_src}" /silvasonic/recorder/mic0/data/raw/seg001.flac',
            ]
        )
        cmd_file = tmp_path / "add_rec.cmd"
        cmd_file.write_text(cmds + "\n", encoding="utf-8")
        subprocess.run(["debugfs", "-w", "-f", str(cmd_file), target], check=True)
        rec_src.unlink()
        cmd_file.unlink()
    return built, cache, batch, sec, disk_path, disk, res


def _hash_range(path: Path, offset: int, size: int) -> str:
    """Exact byte-for-byte digest of ``[offset, offset + size)`` using SEEK_DATA/SEEK_HOLE."""
    import errno

    end = offset + size
    h = hashlib.sha256(f"range={offset}:{end};".encode("ascii"))
    fd = os.open(str(path), os.O_RDONLY)
    try:
        pos = offset
        while pos < end:
            try:
                data_start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                raise
            if data_start >= end:
                break
            data_end = min(end, os.lseek(fd, data_start, os.SEEK_HOLE))
            h.update(f"extent={data_start}:{data_end};".encode("ascii"))
            cur = data_start
            while cur < data_end:
                chunk = os.pread(fd, min(4 * 1024 * 1024, data_end - cur), cur)
                if not chunk:
                    break
                h.update(chunk)
                cur += len(chunk)
            pos = data_end
    finally:
        os.close(fd)
    return h.hexdigest()


def _debugfs_stat_entry(
    disk_path: Path, data_off: int, inner_path: str
) -> tuple[str, int, int, int]:
    from _provision import writer_child

    target = f"{disk_path}?offset={data_off}"
    out, errs = writer_child._run_debugfs_script(
        target,
        [f'stat "{inner_path}"'],
        write=False,
        work_dir=disk_path.parent,
    )
    assert not errs, errs
    parsed = writer_child._parse_debugfs_stat_blocks(out, [inner_path])
    assert inner_path in parsed, out
    return parsed[inner_path]


def _debugfs_exists(disk_path: Path, data_off: int, inner_path: str) -> bool:
    from _provision import disks

    status, _out, _err = disks._run_debugfs_ro_status(disk_path, data_off, f'stat "{inner_path}"')
    return status == "ok"


class TestEnrolRefusalsR7:
    """R7: every refusal case has its own message, writes nothing, and registers nothing."""

    def test_r7_confirmation_shows_disk_and_station_and_decline_aborts_untouched(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: read-only inspection first, single confirmation showing disk & station, decline."""
        from _provision import writer

        _built, _cache, batch, _sec, disk_path, disk, write_res = _write_offline_medium(tmp_path)
        before = _sparse_disk_fingerprint(disk_path)
        prompts: list[str] = []

        def _decline(prompt: str) -> str:
            prompts.append(prompt)
            return "n"

        with pytest.raises(writer.WriteAbortedError):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=_decline,
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert len(prompts) == 1
        assert "CARD-OFF-001" in prompts[0]
        assert "Offline One" in prompts[0]
        assert write_res.station_id in prompts[0]
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_r7_refuses_another_stations_medium(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: another station's medium is refused with its own message, untouched, unregistered."""
        from _provision import disks, writer

        built, cache, batch, sec, disk_a_path, _disk_a, _res_a = _write_offline_medium(
            tmp_path,
            station_names=("Station A", "Station B"),
            station_name="Station A",
            serial="CARD-A",
            disk_name="card_a.raw",
        )
        disk_b_path = _make_sparse_disk(tmp_path / "card_b.raw")
        disk_b = _disk_info_for_sparse(disk_b_path, serial="CARD-B")
        writer.write_station(
            batch,
            station_name="Station B",
            device=disk_b_path,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            facts_reader=lambda: [disk_b],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(disk_b),
            _allow_sparse_file_for_tests=True,
        )
        before_b = _sparse_disk_fingerprint(disk_b_path)

        with pytest.raises(disks.DiskRefusalError, match="belongs to another station"):
            writer.enrol_station(
                batch,
                station_name="Station A",
                device=disk_b_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk_b],
                confirm_fn=lambda _p: pytest.fail("must not prompt for wrong station medium"),
                enrol_child_runner=_enrol_child_for(disk_b),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_b_path) == before_b
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        disk_a_path.unlink(missing_ok=True)
        disk_b_path.unlink(missing_ok=True)

    def test_r7_refuses_medium_without_identifier(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: medium without identity/station-id is refused with its own message."""
        from _provision import disks, writer

        _built, _cache, batch, _sec, disk_path, _disk, _res = _write_offline_medium(tmp_path)
        no_id_path = _create_station_gpt_disk(tmp_path / "no_id.raw", station_id=None)
        no_id_disk = _disk_info_for_sparse(no_id_path, serial="CARD-NOID")
        before = _sparse_disk_fingerprint(no_id_path)

        with pytest.raises(
            disks.DiskRefusalError, match=r"no identity/station-id|without an ident"
        ):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=no_id_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [no_id_disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(no_id_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(no_id_path) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        disk_path.unlink(missing_ok=True)
        no_id_path.unlink(missing_ok=True)

    def test_r7_refuses_unreadable_medium(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R7: a medium the reader cannot read is refused with its own message."""
        from _provision import disks, writer

        _built, _cache, batch, _sec, disk_path, disk, _res = _write_offline_medium(tmp_path)
        before = _sparse_disk_fingerprint(disk_path)

        monkeypatch.setattr(
            disks,
            "probe_existing_station_data",
            lambda _p, **_kw: disks.ExistingStationProbe(
                has_six_labels=False,
                unreadable_io_error=True,
                probe_error="cannot read medium (Input/output error)",
            ),
        )
        with pytest.raises(disks.DiskRefusalError, match="cannot read"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_r7_refuses_unfinished_medium_in_ledger_and_on_disk(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: unfinished write (ledger `started` or incomplete disk) is refused."""
        from _provision import disks, ledger, writer

        # Case 1: ledger has only `started` (interrupted write).
        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path / "c1", station_names=("Half Written",)
        )
        p1 = _make_sparse_disk(tmp_path / "c1" / "half.raw")
        d1 = _disk_info_for_sparse(p1, serial="CARD-HALF")

        def _kill_mid(point: str) -> None:
            if point == "after_bootsel":
                raise RuntimeError("power cut mid write")

        with pytest.raises(RuntimeError, match="power cut"):
            writer.write_station(
                batch,
                device=p1,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=lambda: [d1],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(d1, _step_hook=_kill_mid),
                _allow_sparse_file_for_tests=True,
            )
        before1 = _sparse_disk_fingerprint(p1)
        with pytest.raises(ledger.LedgerError, match="unfinished"):
            writer.enrol_station(
                batch,
                station_name="Half Written",
                device=p1,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [d1],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(d1),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(p1) == before1

        # Case 2: ledger is `written`, but inserted disk lacks finished Silvasonic layout/state.
        _b2, _c2, batch2, _s2, p2, _d2, res2 = _write_offline_medium(
            tmp_path / "c2", station_names=("Incomplete Disk",), station_name="Incomplete Disk"
        )
        # Disk with station-id but missing update/state.json and identity/credentials
        incomp_path = _create_station_gpt_disk(
            tmp_path / "c2" / "incomplete.raw", station_id=res2.station_id
        )
        incomp_disk = _disk_info_for_sparse(incomp_path, serial="CARD-INCOMP")
        before2 = _sparse_disk_fingerprint(incomp_path)
        with pytest.raises(disks.DiskRefusalError, match="unfinished"):
            writer.enrol_station(
                batch2,
                station_name="Incomplete Disk",
                device=incomp_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [incomp_disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(incomp_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(incomp_path) == before2
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        p1.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)
        incomp_path.unlink(missing_ok=True)

    def test_r7_refuses_retired_station(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: a station marked retired in the ledger is refused with its own message."""
        from _provision import ledger, writer

        _built, _cache, batch, _sec, disk_path, disk, res = _write_offline_medium(tmp_path)
        lp = ledger.ledger_path_for_batch(batch)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="retired",
                batch_id=res.batch_id,
                station_id=res.station_id,
                name="Offline One",
                host=res.host,
            ),
        )
        before = _sparse_disk_fingerprint(disk_path)
        with pytest.raises(ledger.LedgerError, match="retired"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_r7_refuses_never_written_station(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: a station never written in the ledger is refused with its own message."""
        from _provision import ledger, writer

        _built, _cache, batch, _sec = _setup_batch_and_cache(
            tmp_path, station_names=("Never Written",)
        )
        p = _make_sparse_disk(tmp_path / "blank.raw")
        d = _disk_info_for_sparse(p)
        before = _sparse_disk_fingerprint(p)
        with pytest.raises(ledger.LedgerError, match="never been written"):
            writer.enrol_station(
                batch,
                station_name="Never Written",
                device=p,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(d),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        p.unlink(missing_ok=True)

    def test_r7_refuses_medium_that_already_has_token(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7: a medium that already has fleet.env / fleet-token is refused with its own message."""
        from _provision import disks, writer

        _built, _cache, batch, _sec, disk_path, disk, res = _write_offline_medium(
            tmp_path,
            station_names=("Already Tokened",),
            station_name="Already Tokened",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_asgi_transport(real_fleet_client),
        )
        assert res.token_status == "minted"
        before = _sparse_disk_fingerprint(disk_path)
        tokens_before = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(tokens_before) == 1

        with pytest.raises(disks.DiskRefusalError, match="already has a fleet token"):
            writer.enrol_station(
                batch,
                station_name="Already Tokened",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt"),
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == tokens_before
        disk_path.unlink(missing_ok=True)


class TestEnrolExecutionAndInvarianceR8:
    """R8: registers/revokes/mints, writes at data offset, child re-checks, everything else same."""

    def test_r8_enrol_writes_only_fleet_files_with_exact_owners_modes_and_readback(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R8: enrol writes fleet.env + fleet-token at data offset; nothing else on medium moves."""
        from _provision import writer
        from silvasonic_layout import table

        _built, _cache, batch, _sec, disk_path, disk, write_res = _write_offline_medium(
            tmp_path, add_recording=True
        )
        assert write_res.token_status == "pending"

        # Pre-register a stray token on the server for this station to verify enrol revokes it.
        tr = _asgi_transport(real_fleet_client)
        real_fleet_client.put(
            f"/api/v1/stations/{write_res.station_id}",
            json={"name": "Offline One", "group": "field-north"},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        stray_resp = real_fleet_client.post(
            "/api/v1/station-tokens",
            json={"name": "Offline One", "station_id": write_res.station_id},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert stray_resp.status_code == 201
        stray_id = stray_resp.json()["id"]

        # Snapshot EVERY partition except data (plus MBR & GPT) and EVERY existing file on data.
        parsed_before = table.parse_gpt(disk_path)
        sec_sz = parsed_before.sector_size
        data_part = next(p for p in parsed_before.partitions if p.label == "data")
        data_off = data_part.start_lba * sec_sz

        ent_sectors = table.entry_array_sectors(sec_sz)
        part_hashes_before: dict[str, str] = {
            "primary_gpt": _hash_range(disk_path, 0, (2 + ent_sectors) * sec_sz),
            "backup_gpt": _hash_range(
                disk_path,
                (parsed_before.total_sectors - 1 - ent_sectors) * sec_sz,
                (ent_sectors + 1) * sec_sz,
            ),
        }
        for part in parsed_before.partitions:
            if part.label != "data":
                part_hashes_before[part.label] = _hash_range(
                    disk_path, part.start_lba * sec_sz, part.size_sectors * sec_sz
                )

        # F5: snapshot EVERY directory, file, owner, group, mode, and file digest on `data`.
        tree_before = _snapshot_ext4_tree(disk_path, data_off)
        assert "/identity/station-id" in tree_before
        assert "/identity/credentials" in tree_before
        assert "/host/ssh/ssh_host_ed25519_key" in tree_before
        assert "/silvasonic" in tree_before
        assert "/silvasonic/recorder/mic0/data/raw/seg001.flac" in tree_before
        assert "/identity/fleet.env" not in tree_before
        assert "/identity/credentials/fleet-token" not in tree_before

        # Spy on posix_fadvise + step order to prove page cache is dropped AFTER the last write
        # (fleet.env) and BEFORE final read-back (F5).
        events_trace: list[tuple[str, Any]] = []
        orig_fadvise = os.posix_fadvise

        def _spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
            if advice == os.POSIX_FADV_DONTNEED:
                events_trace.append(("fadvise_dontneed", offset))
            orig_fadvise(fd, offset, length, advice)

        monkeypatch.setattr(os, "posix_fadvise", _spy_fadvise)

        enrol_res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(
                disk, _step_hook=lambda pt: events_trace.append(("step", pt))
            ),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.station_id == write_res.station_id
        assert enrol_res.token_id != stray_id
        assert enrol_res.token_status == "minted"

        # Page cache MUST be dropped for data AFTER the last write (after_write_fleet_env) and
        # BEFORE final read-back completes (after_readback) (F5).
        idx_last_write = events_trace.index(("step", "after_write_fleet_env"))
        idx_readback = events_trace.index(("step", "after_readback"))
        post_write_drops = [
            ev
            for ev in events_trace[idx_last_write:idx_readback]
            if ev == ("fadvise_dontneed", data_off)
        ]
        assert post_write_drops, (
            f"expected POSIX_FADV_DONTNEED after fleet.env write: {events_trace}"
        )

        # Exactly one token on server (stray revoked).
        tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(tokens) == 1
        assert tokens[0]["id"] == enrol_res.token_id

        # Check written fleet.env and fleet-token exact owners, modes, and contents.
        env_stat = _debugfs_stat_entry(disk_path, data_off, "/identity/fleet.env")
        assert env_stat == ("regular", 0, 450, 0o640)
        tok_stat = _debugfs_stat_entry(disk_path, data_off, "/identity/credentials/fleet-token")
        assert tok_stat == ("regular", 0, 0, 0o600)

        env_bytes = _debugfs_cat(disk_path, data_off, "/identity/fleet.env").decode("utf-8")
        assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid\n" in env_bytes
        tok_bytes = _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token").decode(
            "ascii"
        )
        assert tok_bytes.startswith(enrol_res.token_prefix)
        assert tok_bytes.endswith("\n")

        # e2fsck -fn passes cleanly.
        fsck = subprocess.run(
            ["e2fsck", "-fn", f"{disk_path}?offset={data_off}"], capture_output=True
        )
        assert fsck.returncode == 0, fsck.stderr.decode("utf-8", errors="replace")

        # Every non-data partition and GPT is byte-for-byte unchanged.
        for label, want_hash in part_hashes_before.items():
            if label == "primary_gpt":
                got = _hash_range(disk_path, 0, (2 + ent_sectors) * sec_sz)
            elif label == "backup_gpt":
                got = _hash_range(
                    disk_path,
                    (parsed_before.total_sectors - 1 - ent_sectors) * sec_sz,
                    (ent_sectors + 1) * sec_sz,
                )
            else:
                part = next(p for p in parsed_before.partitions if p.label == label)
                got = _hash_range(disk_path, part.start_lba * sec_sz, part.size_sectors * sec_sz)
            assert got == want_hash, f"partition {label} changed during enrol"

        # F5: EVERY other entry on `data` (directories, files, uid, gid, mode, bytes) is unchanged.
        tree_after = _snapshot_ext4_tree(disk_path, data_off)
        assert set(tree_after) - set(tree_before) == {
            "/identity/fleet.env",
            "/identity/credentials/fleet-token",
        }
        assert set(tree_before) - set(tree_after) == set()
        for entry_path, want_entry in tree_before.items():
            assert tree_after[entry_path] == want_entry, (
                f"data entry {entry_path} mutated during enrol: "
                f"before={want_entry} after={tree_after[entry_path]}"
            )
        disk_path.unlink(missing_ok=True)

    def test_r8_root_child_repeats_r7_check_on_opened_device_if_medium_swapped(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R8: if card swaps between inspect and child open, child refuses and token is revoked."""
        from _provision import disks, writer

        _b, _c, batch, _s, card_a_path, disk_a, _res_a = _write_offline_medium(
            tmp_path, station_names=("Swap A",), station_name="Swap A", serial="CARD-READER"
        )
        other_path = _create_station_gpt_disk(tmp_path / "other.raw", station_id=str(uuid.uuid4()))
        disk_other = _disk_info_for_sparse(other_path, serial="CARD-READER")
        before_other = _sparse_disk_fingerprint(other_path)

        # Parent inspects card_a; child opens card_a path which now points to another station's
        # content (simulated via child seeing different disk content or swapped station-id).
        swapped = {"done": False}

        def _confirm(_p: str) -> str:
            # Swap bytes of card_a with other_path to simulate physical card swap in reader.
            swapped["done"] = True
            return "y"

        def _child_with_other_facts(plan_path: Path, **_k: Any) -> Any:
            from dataclasses import replace

            from _provision import writer_child

            plan = writer_child.load_enrol_plan(plan_path)
            # Point plan at other_path directly to simulate child reading another station's card.
            altered = replace(
                plan,
                device_path=str(other_path),
                expected_real_path=str(other_path.resolve()),
                expected_st_rdev=disk_other.st_rdev,
                expected_st_ino=disk_other.st_ino,
            )
            return writer_child.execute_enrol_plan(
                altered,
                facts_reader=lambda: [disk_other],
                _allow_sparse_file_for_tests=True,
            )

        with pytest.raises(disks.DiskRefusalError):
            writer.enrol_station(
                batch,
                station_name="Swap A",
                device=card_a_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk_a],
                confirm_fn=_confirm,
                enrol_child_runner=_child_with_other_facts,
                _allow_sparse_file_for_tests=True,
            )
        assert swapped["done"]
        assert _sparse_disk_fingerprint(other_path) == before_other
        # Minted token must have been revoked after child refusal (R10).
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        # F5: also prove the child repeats the R7 check itself even when check_inspected_contents
        # is False (bypassing _verify_inspected_medium_unchanged) on a finished other-station card.
        from _provision import staging, writer_child

        before_card_a = _sparse_disk_fingerprint(card_a_path)
        with staging.stage_fleet_credentials(
            fleet_url="https://fleet.example.invalid",
            fleet_token="sft_test_token_value_123456",
            silvasonic_gid=450,
        ) as staged_creds:
            direct_plan = writer_child.EnrolPlan(
                device_path=str(card_a_path),
                expected_real_path=str(card_a_path.resolve()),
                expected_model=disk_a.model,
                expected_serial=disk_a.serial,
                expected_size_bytes=disk_a.size_bytes,
                expected_st_rdev=disk_a.st_rdev,
                expected_st_ino=disk_a.st_ino,
                expected_station_id=str(uuid.uuid4()),
                fleet_env_path=str(staged_creds.fleet_env_path),
                fleet_token_path=str(staged_creds.fleet_token_path),
                expected_silvasonic_gid=450,
                check_inspected_contents=False,
            )
            with pytest.raises(disks.DiskRefusalError, match="another station"):
                writer_child.execute_enrol_plan(
                    direct_plan,
                    facts_reader=lambda: [disk_a],
                    _allow_sparse_file_for_tests=True,
                )
        assert _sparse_disk_fingerprint(card_a_path) == before_card_a
        card_a_path.unlink(missing_ok=True)
        other_path.unlink(missing_ok=True)

    def test_r8_corrupted_fleet_env_bytes_caught_by_final_readback(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R8 (F5): corrupting /identity/fleet.env before final read-back raises ReadbackError."""
        from _provision import writer, writer_child
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512

        bad_env = tmp_path / "bad_env.txt"
        bad_env.write_text("SILVASONIC_FLEET_URL=https://wrong.example.invalid\n", encoding="utf-8")

        def _corrupt_env(point: str) -> None:
            if point == "after_write_fleet_env":
                script = tmp_path / "corrupt_r8.debugfs"
                script.write_text(
                    f"rm /identity/fleet.env\n"
                    f'write "{bad_env}" /identity/fleet.env\n'
                    f"set_inode_field /identity/fleet.env uid 0\n"
                    f"set_inode_field /identity/fleet.env gid 450\n"
                    f"set_inode_field /identity/fleet.env mode 0{stat.S_IFREG | 0o640:o}\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    ["debugfs", "-w", "-f", str(script), f"{disk_path}?offset={data_off}"],
                    check=True,
                    capture_output=True,
                )

        with pytest.raises(
            writer_child.ReadbackError, match=r"final read-back mismatch.*fleet\.env"
        ):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk, _step_hook=_corrupt_env),
                _allow_sparse_file_for_tests=True,
            )
        disk_path.unlink(missing_ok=True)


class TestEnrolDirtyJournalR9:
    """R9: dirty data ext4 journal is refused with remedy, untouched and unrepaired."""

    @pytest.mark.parametrize("dirty_mode", ["needs_recovery", "not_clean"])
    def test_r9_dirty_data_filesystem_is_refused_with_remedy_and_untouched(
        self, tmp_path: Path, real_fleet_client: TestClient, dirty_mode: str
    ) -> None:
        """R9: uncleanly unmounted data ext4 is refused with remedy, never repaired or written."""
        from _provision import disks, writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _res = _write_offline_medium(
            tmp_path, add_recording=True
        )
        parsed = table.parse_gpt(disk_path)
        data_part = next(p for p in parsed.partitions if p.label == "data")
        data_off = data_part.start_lba * parsed.sector_size
        target = f"{disk_path}?offset={data_off}"

        if dirty_mode == "needs_recovery":
            subprocess.run(["debugfs", "-w", "-R", "feature needs_recovery", target], check=True)
        else:
            subprocess.run(["debugfs", "-w", "-R", "set_super_value state 0", target], check=True)

        before = _sparse_disk_fingerprint(disk_path)
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt for dirty filesystem"),
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.rule == disks.RULE_DIRTY_FS
        msg = str(exc_info.value).lower()
        assert "journal" in msg or "unmounted" in msg, msg
        assert "e2fsck" in msg, msg
        # Medium MUST be byte-for-byte untouched (not repaired behind operator's back).
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("dirty_state", ["needs_recovery", "not_clean", "clean_with_errors"])
    def test_l6_named_remedy_clears_each_dirty_ext4_state_and_enrol_succeeds(
        self, tmp_path: Path, real_fleet_client: TestClient, dirty_state: str
    ) -> None:
        """L6 (review 4, probe p8): running the named e2fsck remedy clears every state for enrol."""
        import re
        import shlex

        from _provision import disks, writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _res = _write_offline_medium(
            tmp_path, add_recording=True
        )
        parsed = table.parse_gpt(disk_path)
        data_part = next(p for p in parsed.partitions if p.label == "data")
        data_off = data_part.start_lba * parsed.sector_size
        target = f"{disk_path}?offset={data_off}"

        if dirty_state == "needs_recovery":
            subprocess.run(["debugfs", "-w", "-R", "feature needs_recovery", target], check=True)
        elif dirty_state == "not_clean":
            subprocess.run(["debugfs", "-w", "-R", "set_super_value state 0", target], check=True)
        else:
            subprocess.run(["debugfs", "-w", "-R", "set_super_value state 3", target], check=True)

        tr = _asgi_transport(real_fleet_client)
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: pytest.fail("must not prompt for dirty filesystem"),
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.rule == disks.RULE_DIRTY_FS
        msg = str(exc_info.value)
        m_cmd = re.search(r"sudo\s+(e2fsck\s+[^'\"]+?)\s+<data-partition>", msg)
        assert m_cmd is not None, f"expected 'sudo e2fsck ... <data-partition>' remedy in: {msg}"

        # Extract the data partition sparsely via SEEK_DATA/SEEK_HOLE to a standalone file
        # (offset 0, like a real /dev/sdX6 partition) so e2fsck's post-journal re-open does not
        # stumble on ?offset=..., run the exact named command, and copy data extents back.
        def _copy_sparse_extents(
            src_path: Path, src_base: int, dst_path: Path, dst_base: int, length: int
        ) -> None:
            with src_path.open("rb") as sf, dst_path.open("r+b") as df:
                sfd, dfd = sf.fileno(), df.fileno()
                end = src_base + length
                pos = src_base
                while pos < end:
                    try:
                        d_start = os.lseek(sfd, pos, os.SEEK_DATA)
                    except OSError:
                        break
                    if d_start >= end:
                        break
                    try:
                        d_end = min(os.lseek(sfd, d_start, os.SEEK_HOLE), end)
                    except OSError:
                        d_end = end
                    os.lseek(sfd, d_start, os.SEEK_SET)
                    os.lseek(dfd, dst_base + (d_start - src_base), os.SEEK_SET)
                    rem = d_end - d_start
                    while rem > 0:
                        buf = os.read(sfd, min(1024 * 1024, rem))
                        if not buf:
                            break
                        os.write(dfd, buf)
                        rem -= len(buf)
                    pos = d_end

        data_size = data_part.size_sectors * parsed.sector_size
        part_img = tmp_path / "data_part.img"
        with part_img.open("wb") as f:
            f.truncate(data_size)
        _copy_sparse_extents(disk_path, data_off, part_img, 0, data_size)

        remedy_argv = [*shlex.split(m_cmd.group(1)), str(part_img)]
        if dirty_state == "needs_recovery":
            assert "journal_only" in remedy_argv, remedy_argv
        else:
            assert "-f" in remedy_argv and "journal_only" not in remedy_argv, remedy_argv

        # Run the exact named command (non-interactively answering yes since pytest has no tty).
        if "-y" not in remedy_argv and "-p" not in remedy_argv:
            run_argv = [remedy_argv[0], "-y", *remedy_argv[1:]]
        else:
            run_argv = remedy_argv
        proc = subprocess.run(run_argv, capture_output=True, text=True, check=False)
        assert proc.returncode in {0, 1}, f"remedy {run_argv} failed: {proc.stdout}\n{proc.stderr}"

        _copy_sparse_extents(part_img, 0, disk_path, data_off, data_size)
        part_img.unlink(missing_ok=True)

        # Enrol MUST now succeed and leave 1 live token on the server.
        enrol_res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [enrol_res.token_id]
        disk_path.unlink(missing_ok=True)


class TestEnrolCrashRecoveryAndLedgerR10R11:
    """R10: never fleet.env without usable token; killed at every step recovers cleanly. R11."""

    @pytest.mark.parametrize(
        "kill_point",
        [
            "before_write_token",
            "after_write_token",
            "before_write_fleet_env",
            "after_write_fleet_env",
        ],
    )
    def test_r10_kill_at_every_step_never_leaves_fleet_env_without_usable_token(
        self, tmp_path: Path, real_fleet_client: TestClient, kill_point: str
    ) -> None:
        """R10: kill at every step leaves neither, both (usable), or resumable by next enrol."""
        from _provision import ledger, writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _write_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        tr = _asgi_transport(real_fleet_client)

        def _hook(point: str) -> None:
            if point == kill_point:
                raise RuntimeError(f"simulated kill at {kill_point}")

        with pytest.raises(RuntimeError, match=f"simulated kill at {kill_point}"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk, _step_hook=_hook),
                _allow_sparse_file_for_tests=True,
            )

        # Ledger MUST NOT have `enrolled` yet (R11).
        evs_after_kill = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert evs_after_kill[-1].event == "written"

        has_env = _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        has_tok = _debugfs_exists(disk_path, data_off, "/identity/credentials/fleet-token")
        server_tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]

        if kill_point == "before_write_token":
            assert not has_env and not has_tok
            assert server_tokens == [], "token minted before medium held it must be revoked"
        elif kill_point in {"after_write_token", "before_write_fleet_env"}:
            # fleet.env MUST NOT exist yet; token revoked; next enrol finishes cleanly.
            assert not has_env
            assert has_tok
            assert server_tokens == []
        else:
            # after_write_fleet_env: both files exist and token on server is still live!
            assert has_env and has_tok
            assert len(server_tokens) == 1
            tok_on_disk = (
                _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token")
                .decode("ascii")
                .strip()
            )
            assert tok_on_disk.startswith(server_tokens[0]["token_prefix"])

        # For EVERY kill point (including after_write_fleet_env, F3), the next enrol finishes
        # cleanly and leaves EXACTLY ONE token on the server matching the medium.
        res2 = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        assert _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        assert _debugfs_exists(disk_path, data_off, "/identity/credentials/fleet-token")
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(toks_final) == 1
        assert toks_final[0]["id"] == res2.token_id
        tok_final_disk = (
            _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token")
            .decode("ascii")
            .strip()
        )
        assert tok_final_disk.startswith(res2.token_prefix)
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"
        disk_path.unlink(missing_ok=True)

    def test_r10_staging_failure_after_minting_revokes_token(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R10: failure after token minted and before medium holds it revokes the token."""
        from _provision import staging, writer

        _b, _c, batch, _s, disk_path, disk, _res = _write_offline_medium(tmp_path)
        before = _sparse_disk_fingerprint(disk_path)

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise staging.StagingError("cannot stage credentials")

        monkeypatch.setattr(staging, "stage_fleet_credentials", _boom)
        with pytest.raises(staging.StagingError):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_r11_enrolled_counts_as_written_with_token_for_check_write_and_replace(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R11: ledger gets enrolled only after read-back; check/write/replace treat as done."""
        from _provision import ledger, writer

        built, cache, batch, sec, disk_path, disk, write_res = _write_offline_medium(tmp_path)
        res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_asgi_transport(real_fleet_client),
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert [e.event for e in events] == ["started", "written", "enrolled"]
        assert events[-1].token_id == res.token_id
        assert events[-1].token_status == "minted"
        assert events[-1].medium is not None
        assert events[-1].medium.gpt_guid == write_res.gpt_guid

        # 1. `check` treats the enrolled station as done.
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_SCRIPT),
                "check",
                str(batch),
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        chk = json.loads(proc.stdout)
        assert chk["ok"] is True
        assert chk["done_stations"] == ["Offline One"]

        # 2. `write` refuses the enrolled station as already done.
        with pytest.raises(ledger.LedgerError, match="already enrolled"):
            writer.write_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_write_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )

        # 3. Ledger allows `replace` on an enrolled station with its station_id and token_id.
        rep_claim = ledger.claim_station_for_retry_or_replace(
            ledger.ledger_path_for_batch(batch),
            batch_id=write_res.batch_id,
            name="Offline One",
            host=write_res.host,
            bundle_release=write_res.bundle_release,
            bundle_sha256=built.bundle_sha256,
            replace=True,
        )
        assert rep_claim.station_id == write_res.station_id
        disk_path.unlink(missing_ok=True)


class TestReview1FindingF3AndF7EnrolRecovery:
    """F3 (medium) & F7 (low): enrol post-fleet.env recovery and revoke-after-readback order."""

    @pytest.mark.parametrize("mode", ["killed_before_readback", "readback_mismatch"])
    def test_f3_enrol_stopped_after_fleet_env_or_readback_mismatch_recovers_on_next_enrol(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        mode: str,
    ) -> None:
        """F3: post-fleet.env stop or readback mismatch is unfinished enrol; next run finishes."""
        from _provision import ledger, writer, writer_child
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, write_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        tr = _asgi_transport(real_fleet_client)

        bad_env = tmp_path / "corrupt_fleet.env"
        bad_env.write_text("SILVASONIC_FLEET_URL=\n", encoding="utf-8")

        def _hook(point: str) -> None:
            if point == "after_write_fleet_env":
                if mode == "killed_before_readback":
                    raise RuntimeError("killed before readback")
                script = tmp_path / "corrupt_fleet_env.debugfs"
                script.write_text(
                    f"rm /identity/fleet.env\n"
                    f'write "{bad_env}" /identity/fleet.env\n'
                    f"set_inode_field /identity/fleet.env uid 0\n"
                    f"set_inode_field /identity/fleet.env gid 450\n"
                    f"set_inode_field /identity/fleet.env mode 0{stat.S_IFREG | 0o640:o}\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    ["debugfs", "-w", "-f", str(script), f"{disk_path}?offset={data_off}"],
                    check=True,
                    capture_output=True,
                )

        expected_exc = (
            RuntimeError if mode == "killed_before_readback" else writer_child.ReadbackError
        )
        with pytest.raises(expected_exc):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk, _step_hook=_hook),
                _allow_sparse_file_for_tests=True,
            )

        assert _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "written"

        # Next `enrol` MUST accept the unfinished medium, rewrite both files, leave 1 token,
        # and append `enrolled`.
        res2 = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        assert res2.station_id == write_res.station_id
        env_text = _debugfs_cat(disk_path, data_off, "/identity/fleet.env").decode("utf-8")
        assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid\n" in env_text
        tok_secret = (
            _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token")
            .decode("ascii")
            .strip()
        )
        assert tok_secret.startswith(res2.token_prefix)
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(toks_final) == 1
        assert toks_final[0]["id"] == res2.token_id
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"
        disk_path.unlink(missing_ok=True)

    def test_f7_enrol_keeps_old_token_valid_on_failure_and_revokes_only_after_readback(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """F7: offline replace + failed enrol keeps old token; success revokes after readback."""
        from _provision import disks, fleet_client, writer

        tr = _asgi_transport(real_fleet_client)
        built, cache, batch, sec, old_path, _old_disk, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Order Enrol",),
            station_name="Order Enrol",
            serial="OLD-F7-1",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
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
            raise fleet_client.FleetUnavailableError("server offline", reason_kind="unreachable")

        new_path = _make_sparse_disk(tmp_path / "new_f7.raw")
        new_disk = _disk_info_for_sparse(new_path, serial="NEW-F7-2")
        rep = writer.replace_station(
            batch,
            station_name="Order Enrol",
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

        # 1. Enrol fails in child before touching disk -> new token revoked, OLD token stays valid!
        def _refuse_in_child(point: str) -> None:
            if point == "before_write_token":
                raise disks.DiskRefusalError(disks.RULE_PRE_WRITE, "write-protected reader")

        with pytest.raises(disks.DiskRefusalError):
            writer.enrol_station(
                batch,
                station_name="Order Enrol",
                device=new_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [new_disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(new_disk, _step_hook=_refuse_in_child),
                _allow_sparse_file_for_tests=True,
            )
        toks_after_fail = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_after_fail] == [old_token_id]

        # 2. Succeeding enrol keeps old token live until read-back finishes, then revokes it.
        tokens_mid_write: list[set[str]] = []

        def _spy_mid_enrol(point: str) -> None:
            if point == "after_write_fleet_env":
                tokens_mid_write.append(
                    {
                        t["id"]
                        for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
                    }
                )

        res = writer.enrol_station(
            batch,
            station_name="Order Enrol",
            device=new_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [new_disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(new_disk, _step_hook=_spy_mid_enrol),
            _allow_sparse_file_for_tests=True,
        )
        assert len(tokens_mid_write) == 1
        assert old_token_id in tokens_mid_write[0]
        assert res.token_id in tokens_mid_write[0]
        assert len(tokens_mid_write[0]) == 2

        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_final] == [res.token_id]
        old_path.unlink(missing_ok=True)
        new_path.unlink(missing_ok=True)

    def test_l5_retry_enrol_removes_stale_fleet_env_before_replacing_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L5 (review 2, probe q4): retry killed after token never leaves fleet.env + revoked."""
        from _provision import ledger, writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, write_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        tr = _asgi_transport(real_fleet_client)

        # Run 1: killed AFTER writing fleet.env -> both files exist, token 1 live, ledger pending.
        with pytest.raises(RuntimeError, match="run1 kill"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(
                    disk,
                    _step_hook=lambda pt: (
                        (_ for _ in ()).throw(RuntimeError("run1 kill"))
                        if pt == "after_write_fleet_env"
                        else None
                    ),
                ),
                _allow_sparse_file_for_tests=True,
            )
        assert _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        toks_after_1 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(toks_after_1) == 1
        token1_id = toks_after_1[0]["id"]

        # Run 2: retries enrol, killed right AFTER replacing fleet-token (before Step 2 fleet.env).
        # Parent revokes newly minted token 2; medium MUST NOT keep stale fleet.env beside it!
        with pytest.raises(RuntimeError, match="run2 kill"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(
                    disk,
                    _step_hook=lambda pt: (
                        (_ for _ in ()).throw(RuntimeError("run2 kill"))
                        if pt == "after_write_token"
                        else None
                    ),
                ),
                _allow_sparse_file_for_tests=True,
            )
        assert not _debugfs_exists(disk_path, data_off, "/identity/fleet.env"), (
            "stale fleet.env remained beside a revoked token on enrol retry"
        )
        toks_after_2 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_after_2] == [token1_id]

        # Run 3: finishes cleanly, revokes token 1 after read-back, leaves 1 token + enrolled.
        res3 = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        assert res3.station_id == write_res.station_id
        assert _debugfs_exists(disk_path, data_off, "/identity/fleet.env")
        assert _debugfs_exists(disk_path, data_off, "/identity/credentials/fleet-token")
        toks_final = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in toks_final] == [res3.token_id]
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "enrolled"
        disk_path.unlink(missing_ok=True)

    def test_l2_corrupted_token_caught_before_writing_fleet_env(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L2 (review 3, fault a6): Step 1 token byte read-back aborts BEFORE writing fleet.env."""
        from _provision import ledger, writer, writer_child
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _w_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        tr = _asgi_transport(real_fleet_client)

        bad_tok = tmp_path / "corrupt_fleet_token"
        bad_tok.write_bytes(b"corrupted-token-bytes\n")

        def _corrupt_token_before_readback(point: str) -> None:
            if point == "before_token_readback":
                script = tmp_path / "corrupt_tok.debugfs"
                # Keep valid 0:0 0600 metadata so only the Step 1 byte comparison catches it.
                script.write_text(
                    f"rm /identity/credentials/fleet-token\n"
                    f'write "{bad_tok}" /identity/credentials/fleet-token\n'
                    f"set_inode_field /identity/credentials/fleet-token uid 0\n"
                    f"set_inode_field /identity/credentials/fleet-token gid 0\n"
                    f"set_inode_field /identity/credentials/fleet-token mode "
                    f"0{stat.S_IFREG | 0o600:o}\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    ["debugfs", "-w", "-f", str(script), f"{disk_path}?offset={data_off}"],
                    check=True,
                    capture_output=True,
                )

        with pytest.raises(writer_child.ReadbackError, match="fleet-token"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(
                    disk, _step_hook=_corrupt_token_before_readback
                ),
                _allow_sparse_file_for_tests=True,
            )

        # Step 2 (fleet.env) MUST NOT have been reached, freshly minted token MUST be revoked,
        # and the ledger MUST stay at `written`.
        assert not _debugfs_exists(disk_path, data_off, "/identity/fleet.env"), (
            "fleet.env was written even though Step 1 fleet-token read-back failed"
        )
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        assert ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1].event == "written"
        disk_path.unlink(missing_ok=True)

    def test_l1_enrol_failed_revocation_of_new_token_is_named_and_in_ledger(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """L1 (review 4, probe p2): failed enrol token revoke names station, token, cmd + ledger."""
        from _provision import fleet_client, ledger, writer

        _b, _c, batch, _s, disk_path, disk, _w_res = _write_offline_medium(tmp_path)
        base_tr = _asgi_transport(real_fleet_client)

        def _fail_delete(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise fleet_client.FleetUnavailableError("lost", reason_kind="unreachable")
            return base_tr(m, u, h, b, t)

        msgs: list[str] = []

        def _boom(pt: str) -> None:
            if pt == "before_token_readback":
                raise RuntimeError("boom before readback")

        with pytest.raises(RuntimeError, match="boom before readback") as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_fail_delete,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk, _step_hook=_boom),
                progress_fn=msgs.append,
                _allow_sparse_file_for_tests=True,
            )

        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert len(live) == 1
        orphan_tid = live[0]
        combined = "\n".join([*msgs, str(exc_info.value)])
        assert "Offline One" in combined, combined
        assert orphan_tid in combined, combined
        assert "revoke" in combined.lower(), combined
        assert "enrol" in combined.lower(), combined

        evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert any(
            ev.token_id == orphan_tid or orphan_tid in ev.unrevoked_token_ids for ev in evs
        ), evs

        # A subsequent enrol revokes the recorded orphan and finishes with 1 live token.
        res2 = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(disk),
            _allow_sparse_file_for_tests=True,
        )
        live_final = [
            t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        ]
        assert live_final == [res2.token_id]
        assert res2.token_id != orphan_tid
        disk_path.unlink(missing_ok=True)


class TestReview4FindingM1AutomountedEnrol:
    """Review 4 M1 & fault m15: enrol defers ext4 checks on desktop-automounted media to child."""

    @staticmethod
    def _automounted_pair(disk_path: Path, serial: str = "M1-AUTO") -> tuple[Any, Any]:
        import dataclasses

        from _provision import disks

        d = _disk_info_for_sparse(disk_path, serial=serial)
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
        return (
            dataclasses.replace(d, children=(ch,)),
            dataclasses.replace(d, children=(dataclasses.replace(ch, mountpoints=()),)),
        )

    @pytest.mark.parametrize("dirty_while_mounted", [False, True])
    def test_m1_enrol_automounted_medium_unmounts_drops_cache_and_succeeds(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        dirty_while_mounted: bool,
    ) -> None:
        """M1 (probe p4) & m15: mounted ext4 defers dirty flag to child after unmount + fadvise."""
        from _provision import disks, writer

        _b, _c, batch, _s, disk_path, _d, _w = _write_offline_medium(tmp_path)
        mounted_d, unmounted_d = self._automounted_pair(disk_path)
        state = {"d": mounted_d}
        off = disks.probe_existing_station_data(disk_path).data_offset_bytes
        assert off is not None
        tgt = f"{disk_path}?offset={off}"
        if dirty_while_mounted:
            subprocess.run(["debugfs", "-w", "-R", "feature needs_recovery", tgt], check=True)

        events: list[str] = []

        def _umount(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            events.append("umount:" + " ".join(cmd))
            state["d"] = unmounted_d
            if dirty_while_mounted:
                subprocess.run(["debugfs", "-w", "-R", "feature ^needs_recovery", tgt], check=True)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        real_fadvise = getattr(os, "posix_fadvise", None)

        def _spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
            if advice == getattr(os, "POSIX_FADV_DONTNEED", 4):
                events.append("fadvise_dontneed")
            if real_fadvise is not None:
                real_fadvise(fd, offset, length, advice)

        prompts: list[str] = []

        def _confirm(p: str) -> str:
            prompts.append(p)
            return "y"

        tr = _asgi_transport(real_fleet_client)
        with monkeypatch.context() as mp:
            if real_fadvise is not None:
                mp.setattr(os, "posix_fadvise", _spy_fadvise)
            res = writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [state["d"]],
                confirm_fn=_confirm,
                enrol_child_runner=_enrol_child_for(lambda: [state["d"]], unmount_runner=_umount),
                _allow_sparse_file_for_tests=True,
            )

        assert any(ev.startswith("umount:") for ev in events), f"umount not called: {events}"
        if real_fadvise is not None:
            um_idx = next(i for i, ev in enumerate(events) if ev.startswith("umount:"))
            assert any(ev == "fadvise_dontneed" for ev in events[um_idx + 1 :]), events
        assert len(prompts) == 1
        assert "mounted" in prompts[0].lower() and "unmount" in prompts[0].lower(), prompts[0]
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [res.token_id]
        disk_path.unlink(missing_ok=True)

    def test_m1_enrol_automounted_still_dirty_after_unmount_refuses_and_revokes_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """M1: if child still sees dirty ext4 after unmount, it refuses and revokes token."""
        from _provision import disks, writer

        _b, _c, batch, _s, disk_path, _d, _w = _write_offline_medium(tmp_path)
        mounted_d, unmounted_d = self._automounted_pair(disk_path, serial="M1-DIRTY")
        state = {"d": mounted_d}
        off = disks.probe_existing_station_data(disk_path).data_offset_bytes
        assert off is not None
        tgt = f"{disk_path}?offset={off}"
        subprocess.run(["debugfs", "-w", "-R", "feature needs_recovery", tgt], check=True)
        before = _sparse_disk_fingerprint(disk_path)

        umount_calls: list[list[str]] = []

        def _umount_leaves_dirty(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            umount_calls.append(cmd)
            state["d"] = unmounted_d
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        tr = _asgi_transport(real_fleet_client)
        with pytest.raises(disks.DiskRefusalError) as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=tr,
                facts_reader=lambda: [state["d"]],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(
                    lambda: [state["d"]], unmount_runner=_umount_leaves_dirty
                ),
                _allow_sparse_file_for_tests=True,
            )

        assert exc_info.value.rule == disks.RULE_DIRTY_FS
        assert umount_calls, "child must unmount before judging dirty flag"
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_m1_enrol_automounted_unreadable_mounted_facts_decided_by_child_after_unmount(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
    ) -> None:
        """M1: unreadable station-id/gid while mounted are deferred to child after unmount."""
        from _provision import disks, writer, writer_child

        _b, _c, batch, _s, disk_path, _d, _w = _write_offline_medium(tmp_path)
        mounted_d, unmounted_d = self._automounted_pair(disk_path, serial="M1-DEFER")
        state = {"d": mounted_d}
        real_probe = disks.probe_existing_station_data(disk_path)

        # Simulate parent inspection seeing unreadable ext4 facts while mounted (only GPT intact).
        mounted_probe = disks.ExistingStationProbe(
            has_six_labels=True,
            station_id=None,
            probe_error="in-flight ext4 metadata while mounted",
            data_needs_recovery=True,
            data_silvasonic_gid=None,
            gpt_guid=real_probe.gpt_guid,
        )

        def _fake_inspect(_path: Path, **_k: Any) -> writer_child.DiskInspection:
            return writer_child.DiskInspection(
                disk=mounted_d,
                all_disks=(mounted_d,),
                station_probe=mounted_probe,
                contents_summary="mounted station disk",
            )

        def _umount(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            state["d"] = unmounted_d
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        tr = _asgi_transport(real_fleet_client)
        res = writer.enrol_station(
            batch,
            station_name="Offline One",
            device=disk_path,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=tr,
            facts_reader=lambda: [state["d"]],
            confirm_fn=lambda _p: "y",
            inspector_runner=_fake_inspect,
            enrol_child_runner=_enrol_child_for(lambda: [state["d"]], unmount_runner=_umount),
            _allow_sparse_file_for_tests=True,
        )
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [res.token_id]
        disk_path.unlink(missing_ok=True)


class TestReview4SurvivingFaultsEnrol:
    """Review 4 mutation pins for enrol & child checks (m01, m02, m09, m10, m13, m14, m18, m21)."""

    def test_m01_child_enrol_refuses_mismatched_gpt_guid(self, tmp_path: Path) -> None:
        """m01: execute_enrol_plan enforces expected_gpt_guid even when check_inspected is off."""
        from _provision import disks, staging, writer_child

        _b, _c, _batch, _s, disk_path, disk, w_res = _write_offline_medium(tmp_path)
        before = _sparse_disk_fingerprint(disk_path)
        with staging.stage_fleet_credentials(
            fleet_url="https://fleet.example.invalid",
            fleet_token="sft_test_token_value_m01_12345",
            silvasonic_gid=450,
        ) as staged_creds:
            plan = writer_child.EnrolPlan(
                device_path=str(disk_path),
                expected_real_path=str(disk_path.resolve()),
                expected_model=disk.model,
                expected_serial=disk.serial,
                expected_size_bytes=disk.size_bytes,
                expected_st_rdev=disk.st_rdev,
                expected_st_ino=disk.st_ino,
                expected_station_id=w_res.station_id,
                fleet_env_path=str(staged_creds.fleet_env_path),
                fleet_token_path=str(staged_creds.fleet_token_path),
                expected_silvasonic_gid=450,
                check_inspected_contents=False,
                expected_gpt_guid=str(uuid.uuid4()),
            )
            with pytest.raises(disks.DiskRefusalError, match="GPT GUID"):
                writer_child.execute_enrol_plan(
                    plan,
                    facts_reader=lambda: [disk],
                    _allow_sparse_file_for_tests=True,
                )
        assert _sparse_disk_fingerprint(disk_path) == before
        disk_path.unlink(missing_ok=True)

    def test_m02_parent_enrol_refuses_wrong_typed_serial_for_fixed_disk_before_fleet_calls(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m02: parent enrol validates typed serial for a fixed disk before registering/minting."""
        import dataclasses

        from _provision import disks, writer

        _b, _c, batch, _s, disk_path, disk, _w_res = _write_offline_medium(
            tmp_path, serial="FIXED-M02"
        )
        fixed_disk = dataclasses.replace(disk, removable=False, tran="nvme")
        base_tr = _asgi_transport(real_fleet_client)
        fleet_calls: list[tuple[str, str]] = []

        def _spy_tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            fleet_calls.append((m, u))
            return base_tr(m, u, h, b, t)

        with pytest.raises(disks.DiskRefusalError) as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_spy_tr,
                facts_reader=lambda: [fixed_disk],
                confirm_fn=lambda _p: "WRONG-SERIAL",
                enrol_child_runner=_enrol_child_for(fixed_disk),
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.rule == disks.RULE_FIXED_DISK
        assert fleet_calls == [], f"fleet API called despite wrong serial: {fleet_calls}"
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_m09_enrol_fast_path_checks_kept_token_still_exists_on_server(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m09 (probe q8): if kept token was revoked on server, enrol mints+writes a fresh one."""
        from _provision import fleet_client, writer

        from tests.unit.test_provision_replace import _make_station_report, _read_token_from_medium

        base_tr = _asgi_transport(real_fleet_client)

        def _fail_delete(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "DELETE":
                raise fleet_client.FleetUnavailableError("down", reason_kind="unreachable")
            return base_tr(m, u, h, b, t)

        built, cache, batch, sec, old_path, _od, w_res = _write_offline_medium(
            tmp_path,
            station_names=("Gone Kept",),
            station_name="Gone Kept",
            serial="OLD-M09",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        p2 = _make_sparse_disk(tmp_path / "m2_m09.raw")
        d2 = _disk_info_for_sparse(p2, serial="NEW-M09")
        rep = writer.replace_station(
            batch,
            station_name="Gone Kept",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_delete,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        assert rep.token_id is not None

        # Delete the replacement's kept token on the server out-of-band.
        del_resp = real_fleet_client.delete(
            f"/api/v1/station-tokens/{rep.token_id}",
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert del_resp.status_code in {200, 204}

        # Enrol MUST NOT take the fast path keeping the dead token; it must mint & write a new one.
        enrol_res = writer.enrol_station(
            batch,
            station_name="Gone Kept",
            device=p2,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        assert enrol_res.token_id != rep.token_id
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [enrol_res.token_id]
        post = real_fleet_client.post(
            "/api/v1/reports",
            json=_make_station_report(w_res.station_id, station_name="Gone Kept"),
            headers={"Authorization": "Bearer " + _read_token_from_medium(p2)},
        )
        assert post.status_code == 204
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_m10_and_m18_enrol_records_failed_post_list_and_settles_on_next_enrol(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m10 & m18 (probe q7): failed post-enrol list sets may_exist; next enrol settles it."""
        from _provision import fleet_client, ledger, writer

        base_tr = _asgi_transport(real_fleet_client)

        def _offline(*_a: Any, **_k: Any) -> tuple[int, Mapping[str, str], bytes]:
            raise fleet_client.FleetUnavailableError("down", reason_kind="unreachable")

        built, cache, batch, sec, old_path, _od, w_res = _write_offline_medium(
            tmp_path,
            station_names=("List Fail",),
            station_name="List Fail",
            serial="OLD-M10",
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
        )
        p2 = _make_sparse_disk(tmp_path / "m2_m10.raw")
        d2 = _disk_info_for_sparse(p2, serial="NEW-M10")
        writer.replace_station(
            batch,
            station_name="List Fail",
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_offline,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_write_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )

        get_count = [0]

        def _fail_second_get(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            if m == "GET" and "station-tokens" in u:
                get_count[0] += 1
                if get_count[0] == 2:
                    raise fleet_client.FleetUnavailableError("list timeout", reason_kind="timeout")
            return base_tr(m, u, h, b, t)

        r1 = writer.enrol_station(
            batch,
            station_name="List Fail",
            device=p2,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=_fail_second_get,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        ev1 = ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1]
        assert ev1.event == "enrolled"
        assert ev1.unrevoked_token_ids == ()
        assert ev1.token_may_exist_on_server is True  # kills m10

        # Create a stray token on server, then settle with second `enrol` (kills m18).
        stray_resp = real_fleet_client.post(
            "/api/v1/station-tokens",
            json={"name": "List Fail", "station_id": w_res.station_id},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert stray_resp.status_code == 201
        r2 = writer.enrol_station(
            batch,
            station_name="List Fail",
            device=p2,
            fleet_admin_url=ADMIN_URL,
            fleet_transport=base_tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        assert r2.token_id == r1.token_id
        live = [t["id"] for t in real_fleet_client.get("/api/v1/station-tokens").json()["items"]]
        assert live == [r1.token_id]
        ev2 = ledger.read_ledger(ledger.ledger_path_for_batch(batch))[-1]
        assert ev2.token_may_exist_on_server is False
        old_path.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_m13_child_enrol_refuses_mismatched_silvasonic_gid(self, tmp_path: Path) -> None:
        """m13: execute_enrol_plan refuses if on-disk /silvasonic GID != expected_silvasonic_gid."""
        from _provision import disks, staging, writer_child

        _b, _c, _batch, _s, disk_path, disk, w_res = _write_offline_medium(tmp_path)
        before = _sparse_disk_fingerprint(disk_path)
        with staging.stage_fleet_credentials(
            fleet_url="https://fleet.example.invalid",
            fleet_token="sft_test_token_value_m13_12345",
            silvasonic_gid=999,
        ) as staged_creds:
            plan = writer_child.EnrolPlan(
                device_path=str(disk_path),
                expected_real_path=str(disk_path.resolve()),
                expected_model=disk.model,
                expected_serial=disk.serial,
                expected_size_bytes=disk.size_bytes,
                expected_st_rdev=disk.st_rdev,
                expected_st_ino=disk.st_ino,
                expected_station_id=w_res.station_id,
                fleet_env_path=str(staged_creds.fleet_env_path),
                fleet_token_path=str(staged_creds.fleet_token_path),
                expected_silvasonic_gid=999,
                check_inspected_contents=False,
                expected_gpt_guid=w_res.gpt_guid,
            )
            with pytest.raises(disks.DiskRefusalError, match="silvasonic GID"):
                writer_child.execute_enrol_plan(
                    plan,
                    facts_reader=lambda: [disk],
                    _allow_sparse_file_for_tests=True,
                )
        assert _sparse_disk_fingerprint(disk_path) == before
        disk_path.unlink(missing_ok=True)

    def test_m14_child_enrol_refuses_corrupt_ext4_failing_pre_fsck(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m14: execute_enrol_plan runs pre-write e2fsck -fn even when superblock says clean."""
        from _provision import disks, writer
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _w_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        target = f"{disk_path}?offset={data_off}"

        # Introduce a structural inode refcount error while keeping Filesystem state = clean.
        subprocess.run(
            ["debugfs", "-w", "-R", "set_inode_field /update/state.json links_count 99", target],
            check=True,
            capture_output=True,
        )
        # Confirm superblock still looks clean to probe, while e2fsck -fn fails.
        probe = disks.probe_existing_station_data(disk_path)
        assert probe.data_needs_recovery is False
        pre_fsck = subprocess.run(["e2fsck", "-fn", target], capture_output=True)
        assert pre_fsck.returncode != 0

        before = _sparse_disk_fingerprint(disk_path)
        with pytest.raises(disks.DiskRefusalError, match="e2fsck -fn") as exc_info:
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk),
                _allow_sparse_file_for_tests=True,
            )
        assert exc_info.value.rule == disks.RULE_DIRTY_FS
        assert _sparse_disk_fingerprint(disk_path) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        disk_path.unlink(missing_ok=True)

    def test_m21_child_enrol_final_readback_verifies_fleet_env_owner_and_mode(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """m21: final read-back catches wrong /identity/fleet.env mode even with exact bytes."""
        from _provision import writer, writer_child
        from silvasonic_layout import table

        _b, _c, batch, _s, disk_path, disk, _w_res = _write_offline_medium(tmp_path)
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512

        def _chmod_fleet_env(point: str) -> None:
            if point == "after_write_fleet_env":
                subprocess.run(
                    [
                        "debugfs",
                        "-w",
                        "-R",
                        f"set_inode_field /identity/fleet.env mode 0{stat.S_IFREG | 0o644:o}",
                        f"{disk_path}?offset={data_off}",
                    ],
                    check=True,
                    capture_output=True,
                )

        with pytest.raises(writer_child.ReadbackError, match=r"fleet\.env.*0644"):
            writer.enrol_station(
                batch,
                station_name="Offline One",
                device=disk_path,
                fleet_admin_url=ADMIN_URL,
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                enrol_child_runner=_enrol_child_for(disk, _step_hook=_chmod_fleet_env),
                _allow_sparse_file_for_tests=True,
            )
        disk_path.unlink(missing_ok=True)
