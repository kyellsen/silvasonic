"""Unit tests for ``provision.py write`` and privileged child (R1-R9, N5, N6)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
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

from tests.unit._provision_fixtures import (
    BuiltTestBundle,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
PROVISION_SCRIPT = PROVISION_DIR / "provision.py"
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
SLOT_DIR = REPO_ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
for _p in (PROVISION_DIR, LAYOUT_DIR, SLOT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

CANARY_GW_HASH = "$2b$12$WRITERCANARYGW0000000uABCDEFGHIJKLMNOPQRSTUVWXYZ01234"
CANARY_WIFI_PSK = "WRITER-CANARY-WIFI-PSK-445566"


def _make_sparse_disk(path: Path, size_bytes: int = 64 * 1000**3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _sparse_disk_fingerprint(path: Path) -> str:
    """Exact byte-for-byte digest of a sparse file via ``SEEK_DATA`` / ``SEEK_HOLE`` (L1)."""
    import errno

    st = path.stat()
    size = st.st_size
    h = hashlib.sha256(f"size={size};".encode("ascii"))
    fd = os.open(str(path), os.O_RDONLY)
    try:
        pos = 0
        while pos < size:
            try:
                data_start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                raise
            if data_start >= size:
                break
            data_end = min(size, os.lseek(fd, data_start, os.SEEK_HOLE))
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


def _disk_info_for_sparse(
    path: Path,
    *,
    name: str = "sdb",
    serial: str = "CARD-SER-001",
    model: str = "Bench USB Reader",
    tran: str = "usb",
    removable: bool = True,
    disk_type: str = "disk",
    children: tuple[Any, ...] = (),
    mountpoints: tuple[str, ...] = (),
    usb_port: str | None = None,
) -> Any:
    from _provision import disks

    rp = path.resolve()
    st = rp.stat()
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=str(rp),
        size_bytes=st.st_size,
        tran=tran,
        removable=removable,
        disk_type=disk_type,
        model=model,
        serial=serial,
        mountpoints=mountpoints,
        children=children,
        is_symlink=path.is_symlink(),
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
        usb_port=usb_port,
    )


def _setup_batch_and_cache(
    work_dir: Path,
    *,
    batch_id: str = "bench-2027",
    station_names: tuple[str, ...] = ("Meadow North", "Brook West"),
    with_fleet: bool = True,
    with_wifi: bool = True,
) -> tuple[BuiltTestBundle, Path, Path, Path]:
    built = build_test_slot_bundle(work_dir / "bundle_src")
    cache_dir = work_dir / "cache"
    for rel_path, blob in built.model_blobs.items():
        dst = cache_dir / "models" / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(blob)

    pubkey = write_test_ssh_pubkey(work_dir / "operator.pub")
    fleet_line = 'fleet_url = "https://fleet.example.invalid"\n' if with_fleet else ""
    wifi_lines = 'wifi = "bench-wifi"\nwifi_country = "DE"\n' if with_wifi else ""
    stations_toml = "\n".join(f'[[stations]]\nname = "{name}"\n' for name in station_names)
    batch_file = work_dir / f"{batch_id}.toml"
    batch_file.write_text(
        f"""[batch]
id = "{batch_id}"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"
{fleet_line}group = "field-north"
update_channel = "stable"

[defaults]
latitude = 54.0
longitude = 10.0
timezone = "Europe/Berlin"
language = "en"
microphone_profile = "generic_usb"
microphones_expected = 1
{wifi_lines}gateway_login = "bench-gw"
ssh_keys = ["{pubkey}"]

{stations_toml}""",
        encoding="utf-8",
    )

    secret_helper = work_dir / "secret_helper.py"
    secret_helper.write_text(
        f"""#!{sys.executable}
import json, sys
kind, ref = sys.argv[1], sys.argv[2]
if kind == "gateway_login":
    print(json.dumps({{"user": "stationadmin", "password_hash": {CANARY_GW_HASH!r}}}))
elif kind == "wifi":
    print(json.dumps({{"ssid": "BenchLabNet", "psk": {CANARY_WIFI_PSK!r}}}))
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    secret_helper.chmod(0o700)
    return built, cache_dir, batch_file, secret_helper


@pytest.fixture
def real_fleet_client(tmp_path: Path) -> Iterator[TestClient]:
    """Real ``central/fleet`` FastAPI admin app in-process on SQLite."""
    db_path = tmp_path / "fleet.db"
    settings = FleetServerSettings(
        DB_PATH=db_path,
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
    # The app closes only the engines it made itself.
    app = create_app(settings)
    with TestClient(
        app,
        base_url="https://fleet-admin.example.invalid",
        follow_redirects=False,
    ) as tc:
        yield tc


def _asgi_transport(tc: TestClient) -> Any:
    def _send(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_s: float,
    ) -> tuple[int, Mapping[str, str], bytes]:
        del timeout_s
        resp = tc.request(method, url, headers=dict(headers), content=body)
        return resp.status_code, dict(resp.headers), resp.content

    return _send


def _debugfs_cat(disk_path: Path, offset_bytes: int, inner_path: str) -> bytes:
    proc = subprocess.run(
        ["debugfs", "-R", f'cat "{inner_path}"', f"{disk_path}?offset={offset_bytes}"],
        check=True,
        capture_output=True,
    )
    return proc.stdout


def _mtype_read(disk_path: Path, offset_bytes: int, fat_path: str) -> bytes:
    proc = subprocess.run(
        ["mtype", "-i", f"{disk_path}@@{offset_bytes}", fat_path],
        check=True,
        capture_output=True,
    )
    return proc.stdout


class TestWriteOrderAndKillRecoveryN6:
    """R2 & N6: exact write order 1..7, blank before step 6, kill at every step recovers cleanly."""

    def test_write_order_and_full_compatibility_r5_r6_r7(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        from _provision import ledger, writer, writer_child
        from silvasonic_layout import table
        from silvasonic_slot import autoboot, boot, confirm, provisioned, state, switcher

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(tmp_path)
        disk_path = _make_sparse_disk(tmp_path / "card64.raw")
        disk = _disk_info_for_sparse(disk_path)

        steps_seen: list[str] = []
        prompts_seen: list[str] = []
        progress_lines: list[str] = []

        def _confirm(prompt_text: str) -> str:
            prompts_seen.append(prompt_text)
            return "y"

        def _child_runner(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                progress_fn=progress_lines.append,
                _allow_sparse_file_for_tests=True,
                _step_hook=steps_seen.append,
            )

        res = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            facts_reader=lambda: [disk],
            confirm_fn=_confirm,
            child_runner=_child_runner,
            progress_fn=progress_lines.append,
            _allow_sparse_file_for_tests=True,
        )

        # R8: confirmation asked ONCE, showing disk, station, and real §2.4 figures.
        assert len(prompts_seen) == 1
        assert "Meadow North" in prompts_seen[0]
        assert "59.6 GiB" in prompts_seen[0]
        assert "48 kHz mono" in prompts_seen[0]

        # Speed: progress lines include bytes, rate, and total at the end.
        joined_prog = "\n".join(progress_lines)
        assert "MB/s" in joined_prog or "MiB/s" in joined_prog
        assert "Total:" in joined_prog

        # R2 & L2: exact step ordering 1..6 and 5-step GPT write order (sector 0 strictly last).
        expected_order = [
            "after_clear_table",
            "after_blkrrpart",
            "after_bootsel",
            "after_boot-a",
            "after_root-a",
            "after_boot-b",
            "after_root-b",
            "after_machine_id_root-a",
            "after_machine_id_root-b",
            "after_data",
            "gpt_after_backup_entries",
            "gpt_after_backup_header",
            "gpt_after_primary_entries",
            "gpt_after_primary_header",
            "gpt_after_protective_mbr",
            "after_gpt",
        ]
        positions = [steps_seen.index(marker) for marker in expected_order]
        assert positions == sorted(positions), steps_seen
        gpt_after_hooks = [s for s in steps_seen if s.startswith("gpt_after_")]
        assert gpt_after_hooks == [
            "gpt_after_backup_entries",
            "gpt_after_backup_header",
            "gpt_after_primary_entries",
            "gpt_after_primary_header",
            "gpt_after_protective_mbr",
        ], gpt_after_hooks

        # R5 & R6: GPT parsed by parse_gpt, bootsel starts at sector 2048 and fits its partition.
        import struct

        parsed_gpt = table.parse_gpt(disk_path)
        assert str(parsed_gpt.disk_guid) == res.gpt_guid
        by_label = {p.label: p for p in parsed_gpt.partitions}
        assert set(by_label) == set(table.PARTITION_LABELS)
        assert by_label["bootsel"].start_lba == 2048

        # R5 (L3): FAT32 BPB sector count must not exceed the bootsel partition size.
        bs_off = by_label["bootsel"].start_lba * 512
        with disk_path.open("rb") as bpb_fh:
            bpb_fh.seek(bs_off)
            bpb = bpb_fh.read(512)
        fat_tot16 = struct.unpack_from("<H", bpb, 0x13)[0]
        fat_tot32 = struct.unpack_from("<I", bpb, 0x20)[0]
        fat_sectors = fat_tot16 or fat_tot32
        assert 0 < fat_sectors <= by_label["bootsel"].size_sectors

        # R6: autoboot.txt in bootsel, state.json read by read_state, mark by provisioned.py.
        ab_bytes = _mtype_read(disk_path, bs_off, "::/autoboot.txt")
        assert ab_bytes == autoboot.AUTOBOOT_CONTENT_A

        data_off = by_label["data"].start_lba * 512
        state_bytes = _debugfs_cat(disk_path, data_off, "/update/state.json")
        mark_bytes = _debugfs_cat(disk_path, data_off, "/update/provisioned.json")
        fleet_env_bytes = _debugfs_cat(disk_path, data_off, "/identity/fleet.env")
        fleet_tok_bytes = _debugfs_cat(disk_path, data_off, "/identity/credentials/fleet-token")
        sid_bytes = _debugfs_cat(disk_path, data_off, "/identity/station-id")
        mid_bytes = _debugfs_cat(disk_path, data_off, "/host/machine-id")

        assert sid_bytes.decode("ascii").strip() == res.station_id
        assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid" in fleet_env_bytes.decode()
        token_secret = fleet_tok_bytes.decode("ascii").strip()
        assert token_secret.startswith("sft_")

        # Machine-id written into BOTH roots and matches data/host/machine-id (R4).
        for root_label in ("root-a", "root-b"):
            r_off = by_label[root_label].start_lba * 512
            assert _debugfs_cat(disk_path, r_off, "/etc/machine-id") == mid_bytes

        # R6: read_state & read_provisioned_mark & real SlotSwitcher.guard() leaves slot B unchanged
        sim_data = tmp_path / "sim_data"
        (sim_data / "update").mkdir(parents=True)
        (sim_data / "update" / "state.json").write_bytes(state_bytes)
        (sim_data / "update" / "provisioned.json").write_bytes(mark_bytes)

        loaded_state = state.read_state(sim_data / "update" / "state.json")
        assert loaded_state is not None
        assert loaded_state.confirmed_slot == "a"
        assert loaded_state.slots["a"].status == "confirmed"
        assert loaded_state.slots["b"].status == "written"
        slot_b_before = loaded_state.slots["b"]

        loaded_mark = provisioned.read_provisioned_mark(sim_data / "update" / "provisioned.json")
        assert loaded_mark is not None
        assert loaded_mark.state == "pending"
        assert loaded_mark.microphones_expected == 1

        sim_bootsel = tmp_path / "sim_bootsel"
        sim_bootsel.mkdir()
        (sim_bootsel / "autoboot.txt").write_bytes(ab_bytes)
        fake_boot = boot.FakeBootBackend(
            bootsel_dir=sim_bootsel,
            booted_slot="a",
            is_trial=False,
        )
        cfg = switcher.SwitcherConfig(
            platform="rpi5-arm64",
            data_dir=sim_data,
            identity_dir=sim_data / "identity",
            run_dir=tmp_path / "sim_run",
            keyring_path=built.keyring_path,
            is_partition_mounted=lambda _label: False,
            free_space_bytes=lambda _path: 100 * 1024 * 1024,
            is_clock_synced=lambda: True,
            running_slot_metadata=lambda: (built.release, "2026-12-24T12:00:00Z"),
            running_slot_schema_head=lambda: 5,
        )
        env = confirm.ConfirmationEnvironment(
            is_data_mounted=lambda: True,
            is_identity_mounted=lambda: True,
            check_topology=lambda: (True, "ok"),
            unit_status=lambda _u: ("active", "success"),
            failed_release_units=lambda: [],
            read_db_schema_version=lambda: 5,
            has_cgroup_memory_controller=lambda: True,
            check_api_health=lambda: (True, "ok"),
            check_gateway_health=lambda: (True, "ok"),
            list_recorder_instances=lambda: [],
            is_unit_active=lambda _u: False,
            unit_main_pid=lambda _u: 0,
            read_proc_exe=lambda _p: None,
            exe_in_release=lambda _e, _r: False,
            read_and_validate_status=lambda _p, _i: (None, None, "none"),
            recorder_status_path=lambda i: tmp_path / f"status-{i}.json",
            recorder_config_path=lambda i: tmp_path / f"cfg-{i}.json",
            prune_set_aside=lambda: None,
            poll_sleep=lambda: None,
        )
        sw = switcher.SlotSwitcher(
            boot_backend=fake_boot,
            config=cfg,
            confirm_env=env,
        )
        guard_res = sw.guard()
        assert guard_res["action"] == "steady"
        after_guard = state.read_state(sim_data / "update" / "state.json")
        assert after_guard is not None
        assert after_guard.slots["b"] == slot_b_before

        # R7: real fleet server holds the prepared station and exactly one bound token.
        st_resp = real_fleet_client.get(f"/api/v1/stations/{res.station_id}")
        assert st_resp.status_code == 200
        assert st_resp.json()["lifecycle"] == "prepared"
        tok_list = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(tok_list) == 1
        assert tok_list[0]["station_id"] == res.station_id

        # Ledger recorded started + written with zero secrets.
        lp = ledger.ledger_path_for_batch(batch_file)
        events = ledger.read_ledger(lp)
        assert [e.event for e in events] == ["started", "written"]
        assert events[1].medium is not None
        assert events[1].medium.gpt_guid == res.gpt_guid
        raw_ledger = lp.read_text(encoding="utf-8")
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK, token_secret):
            assert secret not in raw_ledger
            assert secret not in joined_prog

        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "kill_point",
        [
            "after_clear_table",
            "after_bootsel",
            "after_boot-a",
            "after_root-a",
            "after_boot-b",
            "after_root-b",
            "after_machine_id_root-a",
            "after_data",
            "gpt_before_protective_mbr",
            "gpt_after_primary_header",
            "after_gpt",
        ],
    )
    def test_kill_at_every_step_leaves_blank_disk_and_retry_completes_with_one_token_n6(
        self, tmp_path: Path, real_fleet_client: TestClient, kill_point: str
    ) -> None:
        """R2 & N6: kill at each step (incl. after_gpt) recovers with same id and 1 token."""
        from _provision import ledger, writer, writer_child
        from silvasonic_layout import table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Station One",)
        )
        disk_path = _make_sparse_disk(tmp_path / "kill_disk.raw")
        disk = _disk_info_for_sparse(disk_path)

        class _SimulatedKill(BaseException):
            pass

        def _kill_hook(point: str) -> None:
            if point == kill_point:
                raise _SimulatedKill(f"killed at {point}")

        def _killing_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _step_hook=_kill_hook,
            )

        with pytest.raises(_SimulatedKill):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_killing_child,
                _allow_sparse_file_for_tests=True,
            )

        # Before step 6 protective_mbr: disk has NO valid GPT and sector 0 is still blank!
        # After step 6 (after_gpt, before step 7): GPT exists and retry resumes without --wipe.
        if kill_point == "after_gpt":
            table.parse_gpt(disk_path)
        else:
            with disk_path.open("rb") as fh:
                assert fh.read(512) == b"\x00" * 512
            with pytest.raises(table.TableParseError):
                table.parse_gpt(disk_path)

        # Ledger holds `started` with the first station_id and first token_id.
        lp = ledger.ledger_path_for_batch(batch_file)
        ev_after_kill = ledger.read_ledger(lp)
        assert len(ev_after_kill) == 1
        assert ev_after_kill[0].event == "started"
        first_station_id = ev_after_kill[0].station_id
        first_token_id = ev_after_kill[0].token_id
        assert first_token_id is not None

        # Simulate dead process by pointing .claims.json to a guaranteed-dead PID.
        short = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = short.pid
        short.wait(timeout=10.0)
        claims_file = ledger._claims_path_for_ledger(lp)
        claims_file.write_text(
            json.dumps({"Station One": {"pid": dead_pid, "starttime": None}}),
            encoding="utf-8",
        )

        # Second run completes with the SAME station_id, revokes old token, leaves 1 token!
        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
            )

        res2 = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.station_id == first_station_id
        assert res2.token_id != first_token_id

        # Valid GPT now exists!
        parsed = table.parse_gpt(disk_path)
        assert str(parsed.disk_guid) == res2.gpt_guid

        # Server holds EXACTLY ONE token for this station (the new one; old one revoked!).
        tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(tokens) == 1
        assert tokens[0]["id"] == res2.token_id
        assert tokens[0]["station_id"] == first_station_id

        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("how", ["error", "kill"])
    def test_h1_stop_between_token_and_started_line_recovers_with_one_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        how: str,
    ) -> None:
        """H1: stop after token minting and before staging/child still recovers cleanly."""
        from _provision import staging, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Station One",)
        )
        disk_path = _make_sparse_disk(tmp_path / f"h1_{how}.raw")
        disk = _disk_info_for_sparse(disk_path)

        class _Kill(BaseException):
            pass

        def _boom(*_a: Any, **_k: Any) -> Any:
            if how == "kill":
                raise _Kill("killed while staging")
            raise OSError(28, "No space left on device")

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        with monkeypatch.context() as mp:
            mp.setattr(staging, "stage_station", _boom)
            with pytest.raises((_Kill, OSError)):
                writer.write_station(
                    batch_file,
                    device=disk_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    fleet_admin_url="https://fleet-admin.example.invalid",
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p: "y",
                    child_runner=_ok_child,
                    _allow_sparse_file_for_tests=True,
                )

        # R1 (L1): a failure during staging happens before the child touches the disk, so the
        # freshly minted token is revoked immediately while the prepared station keeps its id.
        tokens_after_1 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert tokens_after_1 == []
        stations_after_1 = real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()[
            "items"
        ]
        first_station_ids = {s["id"] for s in stations_after_1}
        assert len(first_station_ids) == 1

        res2 = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        tokens_after_2 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert {res2.station_id} == first_station_ids
        assert len(tokens_after_2) == 1
        assert tokens_after_2[0]["id"] == res2.token_id
        disk_path.unlink(missing_ok=True)

    def test_l4_lost_post_token_response_is_revoked_on_retry(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """L4: if POST /station-tokens succeeds on server but response is lost, retry revokes it."""
        from _provision import fleet_client, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Lost Post Box",)
        )
        disk_path = _make_sparse_disk(tmp_path / "l4_lost.raw")
        disk = _disk_info_for_sparse(disk_path)
        base_transport = _asgi_transport(real_fleet_client)

        def _drop_post_response(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            status, hdrs, resp_body = base_transport(method, url, headers, body, timeout_s)
            if method == "POST" and url.endswith("/station-tokens"):
                # Server created the token, then the connection dropped before we saw the response!
                raise fleet_client.FleetUnavailableError("connection reset after POST")
            return status, hdrs, resp_body

        class _KillAfterStart(BaseException):
            pass

        def _kill_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            del plan_path
            raise _KillAfterStart("stop before completing pending medium")

        with pytest.raises(_KillAfterStart):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_drop_post_response,
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_kill_child,
                _allow_sparse_file_for_tests=True,
            )

        # Server now holds 1 orphaned token whose id the ledger NEVER learned!
        orphan_tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(orphan_tokens) == 1
        orphan_id = orphan_tokens[0]["id"]

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        # Retry with working transport revokes the unknown orphan token and leaves exactly 1!
        res2 = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=base_transport,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        final_tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(final_tokens) == 1
        assert final_tokens[0]["id"] == res2.token_id
        assert final_tokens[0]["id"] != orphan_id
        disk_path.unlink(missing_ok=True)


class TestChildSelfChecksAndReadbackFaultsR3R4R5:
    """R3 child isolation & zero secrets, R4 seeded debugfs faults, R5 overrun & BLKRRPART."""

    def test_child_refuses_mismatched_plan_and_symlink_swap_and_no_cli_sparse_switch(
        self, tmp_path: Path
    ) -> None:
        from _provision import disks, writer_child

        # 1. No CLI flag or env var enables sparse-file mode on provision.py or writer_child.py.
        p1 = subprocess.run(
            [sys.executable, str(PROVISION_SCRIPT), "write", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "sparse" not in p1.stdout.lower()
        p2 = subprocess.run(
            [
                sys.executable,
                str(PROVISION_DIR / "_provision" / "writer_child.py"),
                "--help",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "sparse" not in p2.stdout.lower()

        # 2. Child refuses if disk model/serial/size differs from plan.
        disk_path = _make_sparse_disk(tmp_path / "d1.raw")
        d1 = _disk_info_for_sparse(disk_path, serial="PLAN-SER", model="Plan Model")
        d_mismatch = _disk_info_for_sparse(disk_path, serial="OTHER-SER", model="Plan Model")

        plan = writer_child.WritePlan(
            device_path=str(disk_path),
            expected_real_path=str(disk_path.resolve()),
            expected_model="Plan Model",
            expected_serial="PLAN-SER",
            expected_size_bytes=d1.size_bytes,
            expected_st_rdev=d1.st_rdev,
            expected_st_ino=d1.st_ino,
            boot_img_path=str(tmp_path / "boot.img"),
            boot_size_bytes=1024,
            boot_sha256="0" * 64,
            root_img_path=str(tmp_path / "root.img"),
            root_size_bytes=1024,
            root_sha256="0" * 64,
            bootsel_dir=str(tmp_path / "bootsel"),
            data_dir=str(tmp_path / "data"),
            data_manifest=(),
            readback_files=(),
        )
        with pytest.raises(disks.DiskRefusalError):
            writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d_mismatch],
                _allow_sparse_file_for_tests=True,
            )

        # 3. Child invoked via main() CLI refuses a sparse file even if env vars are set.
        plan_file = tmp_path / "plan.json"
        plan_file.write_text(json.dumps(plan.to_dict()), encoding="utf-8")
        env = dict(os.environ)
        env["SILVASONIC_PROVISION_ALLOW_SPARSE"] = "1"
        env["SILVASONIC_ALLOW_SPARSE_FILE"] = "1"
        proc_child = subprocess.run(
            [
                sys.executable,
                str(PROVISION_DIR / "_provision" / "writer_child.py"),
                "--plan",
                str(plan_file),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc_child.returncode != 0
        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "fault_name",
        [
            "bootsel_autoboot",
            "image_boot-a",
            "image_root-a",
            "image_boot-b",
            "image_root-b",
            "machine_id_root-a",
            "machine_id_root-b",
            "machine_id_mode",
            "data_chown_uid",
            "data_chown_gid",
            "data_chmod_mode",
            "data_entry_kind",
            "e2fsck_corrupt",
            "corrupt_identity_file",
            "corrupt_slot_after_data_boot-a",
            "corrupt_slot_after_data_boot-b",
            "corrupt_slot_after_data_root-a",
            "corrupt_slot_after_data_root-b",
            "gpt_corrupt_guid",
            "gpt_corrupt_partition",
        ],
    )
    def test_seeded_debugfs_and_overrun_failures_caught_by_readback_r4_r5(
        self, tmp_path: Path, fault_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R4, R5, M2c, L2: each test-side seeded fault is caught by read-back."""
        import stat

        from _provision import writer, writer_child
        from silvasonic_layout import table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Fault Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / f"fault_{fault_name}.raw")
        disk = _disk_info_for_sparse(disk_path)
        layout = table.compute_layout(disk.size_bytes)
        part_off = {p.label: p.offset_bytes(layout.sector_size) for p in layout.partitions}

        orig_run_tool = writer_child._run_tool
        orig_write_img = writer_child.write_image_to_fd
        orig_debugfs_script = writer_child._run_debugfs_script
        orig_write_gpt = writer_child._write_gpt_on_fd

        def _faulty_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            with monkeypatch.context() as mp:
                if fault_name == "bootsel_autoboot":

                    def _wrap_mcopy(cmd: Any, **kw: Any) -> Any:
                        res = orig_run_tool(cmd, **kw)
                        if cmd and cmd[0] == "mcopy":
                            bad_ab = tmp_path / "bad_autoboot.txt"
                            bad_ab.write_bytes(b"[all]\nboot_partition=9\n")
                            orig_run_tool(
                                ["mcopy", "-o", "-i", cmd[2], str(bad_ab), "::/autoboot.txt"],
                                **kw,
                            )
                        return res

                    mp.setattr(writer_child, "_run_tool", _wrap_mcopy)

                elif fault_name.startswith("image_"):
                    target_label = fault_name.removeprefix("image_")
                    target_off = part_off[target_label]

                    def _wrap_write_img(
                        src_path: Path, dst_fd: int, dst_offset: int, expected_size: int, **kw: Any
                    ) -> int:
                        n = orig_write_img(src_path, dst_fd, dst_offset, expected_size, **kw)
                        if dst_offset == target_off:
                            orig_b = os.pread(dst_fd, 1, dst_offset)
                            os.pwrite(dst_fd, bytes([orig_b[0] ^ 0xFF]), dst_offset)
                            os.fsync(dst_fd)
                        return n

                    mp.setattr(writer_child, "write_image_to_fd", _wrap_write_img)

                elif fault_name in {
                    "machine_id_root-a",
                    "machine_id_root-b",
                    "machine_id_mode",
                    "data_chown_uid",
                    "data_chown_gid",
                    "data_chmod_mode",
                    "data_entry_kind",
                    "e2fsck_corrupt",
                    "corrupt_identity_file",
                }:
                    data_off = part_off["data"]
                    root_a_off = part_off["root-a"]
                    root_b_off = part_off["root-b"]

                    def _wrap_debugfs(
                        ext4_target: str, commands: Any, *, write: bool, work_dir: Path, **kw: Any
                    ) -> Any:
                        cmds = list(commands)
                        if write and fault_name in {"machine_id_root-a", "machine_id_root-b"}:
                            want_off = (
                                root_a_off if fault_name == "machine_id_root-a" else root_b_off
                            )
                            if ext4_target.endswith(f"?offset={want_off}"):
                                # Write WRONG 32-hex content with exact expected uid=0/gid=0/0444
                                # so ONLY the content comparison catches it (kills A08)!
                                bad_mid = work_dir / ".bad-mid.tmp"
                                bad_mid.write_bytes(b"f" * 32 + b"\n")
                                cmds = [
                                    f'write "{bad_mid}" /etc/machine-id'
                                    if c.startswith("write ") and c.endswith("/etc/machine-id")
                                    else c
                                    for c in cmds
                                ]
                        elif write and fault_name == "machine_id_mode":
                            if ext4_target.endswith(f"?offset={root_a_off}"):
                                cmds = [
                                    c.replace(
                                        f"0{stat.S_IFREG | 0o444:o}",
                                        f"0{stat.S_IFREG | 0o644:o}",
                                    )
                                    for c in cmds
                                ]
                        elif write and ext4_target.endswith(f"?offset={data_off}"):
                            if fault_name == "data_chown_uid":
                                cmds = [
                                    'set_inode_field "/silvasonic" uid 0'
                                    if c.startswith('set_inode_field "/silvasonic" uid ')
                                    else c
                                    for c in cmds
                                ]
                            elif fault_name == "data_chown_gid":
                                cmds = [
                                    'set_inode_field "/host/journal" gid 0'
                                    if c.startswith('set_inode_field "/host/journal" gid ')
                                    else c
                                    for c in cmds
                                ]
                            elif fault_name == "data_chmod_mode":
                                cmds = [
                                    f'set_inode_field "/identity/gateway.env" mode '
                                    f"0{stat.S_IFREG | 0o644:o}"
                                    if c.startswith('set_inode_field "/identity/gateway.env" mode ')
                                    else c
                                    for c in cmds
                                ]

                        out = orig_debugfs_script(
                            ext4_target, cmds, write=write, work_dir=work_dir, **kw
                        )

                        if write and ext4_target.endswith(f"?offset={data_off}"):
                            if fault_name == "data_entry_kind":
                                caddy = next(
                                    e for e in plan.data_manifest if e.rel_path == "host/caddy"
                                )
                                empty_f = work_dir / ".kind-seed.tmp"
                                empty_f.write_bytes(b"")
                                fmode = stat.S_IFREG | caddy.mode
                                orig_debugfs_script(
                                    ext4_target,
                                    [
                                        "rmdir /host/caddy",
                                        f'write "{empty_f}" /host/caddy',
                                        f"set_inode_field /host/caddy uid {caddy.uid}",
                                        f"set_inode_field /host/caddy gid {caddy.gid}",
                                        f"set_inode_field /host/caddy mode 0{fmode:o}",
                                    ],
                                    write=True,
                                    work_dir=work_dir,
                                    **kw,
                                )
                            elif fault_name == "e2fsck_corrupt":
                                orig_debugfs_script(
                                    ext4_target,
                                    ["set_inode_field / links_count 99"],
                                    write=True,
                                    work_dir=work_dir,
                                    **kw,
                                )
                            elif fault_name == "corrupt_identity_file":
                                bad_id = work_dir / ".corrupt-id.tmp"
                                bad_id.write_bytes(b"CORRUPTED\n")
                                orig_debugfs_script(
                                    ext4_target,
                                    [
                                        "rm /identity/station-id",
                                        f'write "{bad_id}" /identity/station-id',
                                        "set_inode_field /identity/station-id uid 0",
                                        "set_inode_field /identity/station-id gid 0",
                                        f"set_inode_field /identity/station-id mode "
                                        f"0{stat.S_IFREG | 0o644:o}",
                                    ],
                                    write=True,
                                    work_dir=work_dir,
                                    **kw,
                                )
                        return out

                    mp.setattr(writer_child, "_run_debugfs_script", _wrap_debugfs)

                elif fault_name.startswith("corrupt_slot_after_data_"):
                    slot_label = fault_name.removeprefix("corrupt_slot_after_data_")
                    slot_off = part_off[slot_label]

                    def _wrap_e2fsck(cmd: Any, **kw: Any) -> Any:
                        res = orig_run_tool(cmd, **kw)
                        if cmd and cmd[0] == "e2fsck":
                            fd = os.open(str(disk_path), os.O_RDWR)
                            try:
                                orig_b = os.pread(fd, 1, slot_off)
                                os.pwrite(fd, bytes([orig_b[0] ^ 0xFF]), slot_off)
                                os.fsync(fd)
                            finally:
                                os.close(fd)
                        return res

                    mp.setattr(writer_child, "_run_tool", _wrap_e2fsck)

                elif fault_name in {"gpt_corrupt_guid", "gpt_corrupt_partition"}:

                    def _wrap_gpt(fd: int, lay: Any, identifiers: Any, *, hook: Any = None) -> None:
                        alt = table.generate_gpt_identifiers(len(lay.partitions))
                        if fault_name == "gpt_corrupt_guid":
                            bad_ids = table.GptIdentifiers(
                                disk_guid=alt.disk_guid,
                                partition_guids=identifiers.partition_guids,
                            )
                        else:
                            bad_ids = table.GptIdentifiers(
                                disk_guid=identifiers.disk_guid,
                                partition_guids=alt.partition_guids,
                            )
                        orig_write_gpt(fd, lay, bad_ids, hook=hook)

                    mp.setattr(writer_child, "_write_gpt_on_fd", _wrap_gpt)

                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=lambda: [disk],
                    _allow_sparse_file_for_tests=True,
                )

        with pytest.raises(writer_child.ReadbackError):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_faulty_child,
                _allow_sparse_file_for_tests=True,
            )

        # Crucially: every pre-GPT read-back failure stops BEFORE step 6, so no GPT exists!
        if fault_name not in {"gpt_corrupt_guid", "gpt_corrupt_partition"}:
            with pytest.raises(table.TableParseError):
                table.parse_gpt(disk_path)
        disk_path.unlink(missing_ok=True)

    def test_blkrrpart_step_runs_between_clear_table_and_mkfs_and_refuses_stale_partitions_r5(
        self, tmp_path: Path
    ) -> None:
        """R5: BLKRRPART failure or lingering kernel partitions stops BEFORE mkfs.vfat."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Blk Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "blk.raw")
        disk = _disk_info_for_sparse(disk_path)

        # 1. BLKRRPART ioctl error stops before mkfs.vfat with PartitionRereadError.
        events: list[str] = []

        def _failing_blkrrpart(_fd: int, _path: Path) -> None:
            events.append("blkrrpart_called")
            raise writer_child.PartitionRereadError(
                "BLKRRPART failed on /dev/sdb (EBUSY): kernel still holds old partitions"
            )

        def _child_err(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _blkrrpart_fn=_failing_blkrrpart,
                _step_hook=events.append,
            )

        with pytest.raises(writer_child.PartitionRereadError, match="BLKRRPART"):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_child_err,
                _allow_sparse_file_for_tests=True,
            )
        assert "after_clear_table" in events
        assert "blkrrpart_called" in events
        assert "before_bootsel" not in events

        # 2. If kernel still reports old partition children after BLKRRPART, refuse before mkfs.
        stale_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="vfat",
            mountpoints=(),
            is_swap=False,
        )
        disk_after_reread = _disk_info_for_sparse(disk_path, children=(stale_child,))
        read_count = 0

        def _facts_with_stale_part() -> list[Any]:
            nonlocal read_count
            read_count += 1
            # First three reads (discover, --inspect, child pre-write check) have no children;
            # post-BLKRRPART check sees the lingering partition!
            return [disk] if read_count <= 3 else [disk_after_reread]

        def _child_stale(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts_with_stale_part,
                _allow_sparse_file_for_tests=True,
                _blkrrpart_fn=lambda _fd, _p: None,
                _force_blkrrpart_for_tests=True,
            )

        with pytest.raises(writer_child.PartitionRereadError, match="old partition"):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_facts_with_stale_part,
                confirm_fn=lambda _p: "y",
                child_runner=_child_stale,
                _allow_sparse_file_for_tests=True,
            )
        disk_path.unlink(missing_ok=True)


class TestFleetOfflineAndConflictR7AndParallelR8AndRpibootR9:
    """R7 409/offline/404/405, R8 parallel processes & sparse target rule, R9 rpiboot."""

    def test_fleet_409_stops_before_a_byte_is_written(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        from _provision import fleet_client, ledger, writer

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Meadow North",)
        )
        disk_path = _make_sparse_disk(tmp_path / "conflict.raw")
        before_fp = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path)

        # Pre-register "Meadow North" under a DIFFERENT station_id on the real fleet server -> 409!
        resp = real_fleet_client.put(
            f"/api/v1/stations/{uuid.uuid4()}",
            json={"name": "Meadow North", "group": "field-north"},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert resp.status_code == 201

        with pytest.raises(fleet_client.FleetConflictError):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )

        # Disk is byte-for-byte unchanged and ledger has zero entries!
        assert _sparse_disk_fingerprint(disk_path) == before_fp
        lp = ledger.ledger_path_for_batch(batch_file)
        assert not lp.exists() or ledger.read_ledger(lp) == []
        disk_path.unlink(missing_ok=True)

    def test_m2_unreadable_station_device_refused_before_confirm_register_and_token(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: I/O error refuses before prompt/fleet/ledger; child fails closed on EACCES too."""
        from _provision import disks, ledger, writer, writer_child

        from tests.unit.test_provision_disks import _create_station_gpt_disk

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Station One",)
        )
        disk_path = _create_station_gpt_disk(
            tmp_path / "station_unreadable.raw",
            station_id=str(uuid.uuid4()),
            recording_file=("silvasonic/recorder/mic0/seg.flac", b"fLaC"),
        )
        disk = _disk_info_for_sparse(disk_path)
        asked: list[str] = []

        def _io_error_probe(_p: Path, **_kw: Any) -> disks.ExistingStationProbe:
            return disks.ExistingStationProbe(
                has_six_labels=False,
                unreadable_io_error=True,
                permission_denied=False,
                probe_error=f"cannot read {disk_path} (Input/output error)",
            )

        try:
            with monkeypatch.context() as mp:
                mp.setattr(disks, "probe_existing_station_data", _io_error_probe)
                with pytest.raises(disks.DiskRefusalError) as exc:
                    writer.write_station(
                        batch_file,
                        device=disk_path,
                        keyring_path=built.keyring_path,
                        cache_dir=cache_dir,
                        secret_command=[str(secret_helper)],
                        fleet_admin_url="https://fleet-admin.example.invalid",
                        fleet_transport=_asgi_transport(real_fleet_client),
                        facts_reader=lambda: [disk],
                        confirm_fn=lambda p: (asked.append(p), "y")[1],
                        _allow_sparse_file_for_tests=True,
                    )
            assert exc.value.rule == disks.RULE_STATION_DATA
            assert asked == []
            lp = ledger.ledger_path_for_batch(batch_file)
            assert not lp.exists() or ledger.read_ledger(lp) == []
            assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

            # Root child (defer_permission_error=False) fails closed on PermissionError too.
            if os.geteuid() != 0:
                disk_path.chmod(0)
                plan = writer_child.WritePlan(
                    device_path=str(disk_path),
                    expected_real_path=str(disk_path.resolve()),
                    expected_model=disk.model,
                    expected_serial=disk.serial,
                    expected_size_bytes=disk.size_bytes,
                    expected_st_rdev=disk.st_rdev,
                    expected_st_ino=disk.st_ino,
                    boot_img_path=str(tmp_path / "boot.img"),
                    boot_size_bytes=4096,
                    boot_sha256="0" * 64,
                    root_img_path=str(tmp_path / "root.img"),
                    root_size_bytes=4096,
                    root_sha256="0" * 64,
                    bootsel_dir=str(tmp_path),
                    data_dir=str(tmp_path),
                    data_manifest=(),
                    readback_files=(),
                )
                with pytest.raises(disks.DiskRefusalError) as exc_child:
                    writer_child.execute_write_plan(
                        plan,
                        facts_reader=lambda: [disk],
                        _allow_sparse_file_for_tests=True,
                    )
                assert exc_child.value.rule == disks.RULE_STATION_DATA
        finally:
            disk_path.chmod(0o600)
            disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("mode", ["unreachable", "404", "405"])
    def test_fleet_unreachable_or_old_server_finishes_with_token_pending_and_no_fleet_env(
        self, tmp_path: Path, mode: str
    ) -> None:
        from _provision import fleet_client, ledger, writer, writer_child
        from silvasonic_layout import table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Offline Box",)
        )
        disk_path = _make_sparse_disk(tmp_path / f"offline_{mode}.raw")
        disk = _disk_info_for_sparse(disk_path)
        messages: list[str] = []

        def _transport(
            method: str,
            url: str,
            headers: Mapping[str, str],
            body: bytes | None,
            timeout_s: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            del method, url, headers, body, timeout_s
            if mode == "unreachable":
                raise fleet_client.FleetUnavailableError("connection refused")
            return int(mode), {}, b'{"detail":"not found"}'

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_transport,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            progress_fn=messages.append,
            _allow_sparse_file_for_tests=True,
        )
        assert res.token_status == "pending"
        assert res.token_id is None
        assert any("pending" in m.lower() and "fleet.env" in m for m in messages)

        # Ledger records token_status="pending" and no token_id.
        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        assert [e.event for e in events] == ["started", "written"]
        assert events[-1].token_status == "pending"
        assert events[-1].token_id is None

        # Medium is finished with valid GPT and NO fleet.env and NO fleet-token!
        parsed = table.parse_gpt(disk_path)
        data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
        for absent in ("/identity/fleet.env", "/identity/credentials/fleet-token"):
            chk = subprocess.run(
                ["debugfs", "-R", f'stat "{absent}"', f"{disk_path}?offset={data_off}"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert "File not found" in chk.stderr
        disk_path.unlink(missing_ok=True)

    def test_two_parallel_processes_on_two_sparse_files_take_two_stations_r8(
        self, tmp_path: Path
    ) -> None:
        """R8: two concurrent OS processes write two sparse files for two distinct stations."""
        from _provision import ledger
        from silvasonic_layout import table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path,
            station_names=("North One", "South Two"),
            with_fleet=False,
        )
        disk1 = _make_sparse_disk(tmp_path / "p1.raw")
        disk2 = _make_sparse_disk(tmp_path / "p2.raw")

        worker_code = f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(PROVISION_DIR)!r})
sys.path.insert(0, {str(LAYOUT_DIR)!r})
sys.path.insert(0, {str(SLOT_DIR)!r})
from _provision import disks, writer, writer_child

disk_path = Path(sys.argv[1])
serial = sys.argv[2]
st = disk_path.stat()
d = disks.DiskInfo(
    name=disk_path.stem,
    path=str(disk_path),
    real_path=str(disk_path.resolve()),
    size_bytes=st.st_size,
    tran="usb",
    removable=True,
    disk_type="disk",
    model="Parallel USB",
    serial=serial,
    st_rdev=st.st_rdev,
    st_ino=st.st_ino,
    is_block_device=False,
    is_regular_file=True,
)
def _child(plan_path: Path, **_kw):
    plan = writer_child.load_write_plan(plan_path)
    return writer_child.execute_write_plan(
        plan, facts_reader=lambda: [d], _allow_sparse_file_for_tests=True
    )

res = writer.write_station(
    Path({str(batch_file)!r}),
    device=disk_path,
    keyring_path=Path({str(built.keyring_path)!r}),
    cache_dir=Path({str(cache_dir)!r}),
    secret_command=[{str(secret_helper)!r}],
    facts_reader=lambda: [d],
    confirm_fn=lambda _p: "y",
    child_runner=_child,
    _allow_sparse_file_for_tests=True,
)
print(json.dumps({{"name": res.station_name, "id": res.station_id, "gpt": res.gpt_guid}}))
"""
        p1 = subprocess.Popen(
            [sys.executable, "-c", worker_code, str(disk1), "PAR-SER-1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", worker_code, str(disk2), "PAR-SER-2"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=120)
        out2, err2 = p2.communicate(timeout=120)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2

        r1 = json.loads(out1.strip().splitlines()[-1])
        r2 = json.loads(out2.strip().splitlines()[-1])
        assert {r1["name"], r2["name"]} == {"North One", "South Two"}
        assert r1["id"] != r2["id"]
        assert r1["gpt"] != r2["gpt"]

        # Both disks have valid GPTs and matching distinct station-ids.
        for dp, rec in ((disk1, r1), (disk2, r2)):
            parsed = table.parse_gpt(dp)
            data_off = next(p for p in parsed.partitions if p.label == "data").start_lba * 512
            sid = _debugfs_cat(dp, data_off, "/identity/station-id").decode("ascii").strip()
            assert sid == rec["id"]

        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        written = [e for e in events if e.event == "written"]
        assert {e.name for e in written} == {"North One", "South Two"}

        disk1.unlink(missing_ok=True)
        disk2.unlink(missing_ok=True)

    def test_sparse_aware_root_write_writes_all_bytes_when_target_not_guaranteed_zero(
        self, tmp_path: Path
    ) -> None:
        """chief_1 Speed (M2b): zero chunk overwritten on dirty target, skipped on clean sparse."""
        from _provision import writer_child

        chunk = writer_child._CHUNK_BYTES
        img_size = 3 * chunk
        dst_off = 512 * 1024
        disk_size = dst_off + img_size + 512 * 1024

        # 3-chunk image (12 MiB): chunk 0 = 0xAA, chunk 1 = full all-zero chunk, chunk 2 = 0xBB.
        src = tmp_path / "root_sparse.img"
        with src.open("wb") as fh:
            fh.write(b"\xaa" * chunk)
            fh.seek(2 * chunk)
            fh.write(b"\xbb" * chunk)
            fh.truncate(img_size)
        expected_sha = hashlib.sha256(src.read_bytes()).hexdigest()

        # Dirty target filled with 0xFF -> MUST write the middle zero chunk (kills A14)!
        dirty_target = tmp_path / "dirty_disk.raw"
        dirty_target.write_bytes(b"\xff" * disk_size)
        fd = os.open(str(dirty_target), os.O_RDWR)
        try:
            assert writer_child.is_sparse_target_zero(fd, dst_off, img_size) is False
            writer_child.write_image_to_fd(src, fd, dst_off, img_size, allow_sparse_skip=True)
            assert os.pread(fd, chunk, dst_off + chunk) == b"\x00" * chunk
            assert writer_child.hash_fd_range(fd, dst_off, img_size) == expected_sha
        finally:
            os.close(fd)

        # Fresh sparse target (guaranteed zeros via SEEK_DATA) -> skips middle zero chunk!
        clean_target = tmp_path / "clean_disk.raw"
        with clean_target.open("wb") as fh:
            fh.truncate(disk_size)
        fd2 = os.open(str(clean_target), os.O_RDWR)
        try:
            assert writer_child.is_sparse_target_zero(fd2, dst_off, img_size) is True
            writer_child.write_image_to_fd(src, fd2, dst_off, img_size, allow_sparse_skip=True)
            assert writer_child.hash_fd_range(fd2, dst_off, img_size) == expected_sha
            # Middle zero chunk was genuinely skipped (allocated bytes < full 12 MiB).
            assert clean_target.stat().st_blocks * 512 < img_size
        finally:
            os.close(fd2)

    def test_rpiboot_write_flow_calls_rpiboot_and_writes_new_usb_disk_r9(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R9: write with rpiboot=True snapshots disks, calls rpiboot, waits for new disk."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("NVMe Station",), with_fleet=False
        )
        host_disk = _disk_info_for_sparse(
            _make_sparse_disk(tmp_path / "host_nvme.raw"),
            name="nvme0n1",
            tran="nvme",
            removable=False,
            serial="HOST-NVME",
        )
        nvme_path = _make_sparse_disk(tmp_path / "pi_nvme.raw")
        pi_disk = _disk_info_for_sparse(
            nvme_path,
            name="sdb",
            tran="usb",
            removable=True,
            serial="PI-NVME-1",
            usb_port="1-2.1",
        )
        usb_root = tmp_path / "sys_usb"
        board_dir = usb_root / "1-2.1"
        board_dir.mkdir(parents=True)
        (board_dir / "idVendor").write_text("0a5c\n", encoding="ascii")
        (board_dir / "idProduct").write_text("2712\n", encoding="ascii")
        (board_dir / "serial").write_text("10000000abcde001\n", encoding="ascii")

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name: str(fake_bin) if name == "rpiboot" else real_which(name),
        )

        rpiboot_called: list[list[str]] = []
        disk_appeared = False

        def _fake_rpiboot_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal disk_appeared
            rpiboot_called.append(list(cmd))
            disk_appeared = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            return [host_disk, pi_disk] if disk_appeared else [host_disk]

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        res = writer.write_station(
            batch_file,
            rpiboot=True,
            bootloader_mode="never",
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            rpiboot_runner=_fake_rpiboot_runner,
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.01,
            _allow_sparse_file_for_tests=True,
        )
        assert rpiboot_called == [
            [
                "sudo",
                "timeout",
                str(disks.RPIBOOT_DISK_MODE_TRY_S),
                str(fake_bin),
                "-i",
                "10000000abcde001",
                "-v",
                "-d",
                str(gadget),
            ]
        ]
        assert res.station_name == "NVMe Station"
        nvme_path.unlink(missing_ok=True)
        (tmp_path / "host_nvme.raw").unlink(missing_ok=True)

    def test_declined_confirmation_and_sudo_child_command_shape_zero_secrets_r3_r8(
        self, tmp_path: Path
    ) -> None:
        """R8 declined confirm leaves disk untouched; R3 sudo command & plan.json hold no secret."""
        from _provision import ledger, writer

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Confirm Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "declined.raw")
        before = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path)

        with pytest.raises(writer.WriteAbortedError):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "n",
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        lp = ledger.ledger_path_for_batch(batch_file)
        assert not lp.exists() or ledger.read_ledger(lp) == []

        # Verify sudo child command shape and plan.json contain ZERO secrets (R3).
        captured_cmd: list[str] = []
        captured_plan_text = ""

        def _spy_sudo(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal captured_plan_text
            captured_cmd.extend(cmd)
            plan_idx = cmd.index("--plan") + 1
            captured_plan_text = Path(cmd[plan_idx]).read_text(encoding="utf-8")
            fake_out = json.dumps(
                {
                    "gpt_guid": str(uuid.uuid4()),
                    "total_bytes": 1024,
                    "total_seconds": 0.1,
                    "steps": [],
                }
            ).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, fake_out, b"")

        writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=lambda plan_path, redactor=None, progress_fn=None: (
                writer.run_sudo_writer_child(
                    plan_path,
                    redactor=redactor,
                    progress_fn=progress_fn,
                    runner=_spy_sudo,
                )
            ),
            _allow_sparse_file_for_tests=True,
        )
        assert captured_cmd[0] == "sudo"
        assert captured_cmd[2].endswith("writer_child.py")
        assert "--plan" in captured_cmd
        for secret in (CANARY_GW_HASH, CANARY_WIFI_PSK):
            assert secret not in " ".join(captured_cmd)
            assert secret not in captured_plan_text
        disk_path.unlink(missing_ok=True)

    def test_m3_progress_lines_stream_live_while_sudo_child_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3 (chief_1 Speed): progress lines reach operator live before child finishes."""
        import time

        from _provision import writer

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_sudo = fake_bin / "sudo"
        fake_sudo.write_text(
            "#!/bin/sh\n"
            'echo "  [bootsel] 0.00 MiB in 0.10 s (0.0 MiB/s)" >&2\n'
            "sleep 1.5\n"
            'echo "  [boot-a] 1.00 MiB in 1.50 s (0.7 MiB/s)" >&2\n'
            'echo \'{"gpt_guid": "00000000-0000-4000-8000-000000000000", '
            '"total_bytes": 1, "total_seconds": 1.6, "steps": []}\'\n',
            encoding="utf-8",
        )
        fake_sudo.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        seen: list[tuple[float, str]] = []
        t0 = time.monotonic()
        res = writer.run_sudo_writer_child(
            tmp_path / "plan.json",
            progress_fn=lambda line: seen.append((time.monotonic() - t0, line)),
        )
        assert res.gpt_guid == "00000000-0000-4000-8000-000000000000"
        assert len(seen) >= 2
        assert seen[0][0] < 1.0, f"first step line arrived only after child finished: {seen}"

    def test_l2_desktop_unmount_runs_inside_single_root_child_without_parent_sudo(
        self, tmp_path: Path
    ) -> None:
        """L2: desktop mounts unmount inside the ONE root child (no separate parent sudo)."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Desk Mount Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "desk_mount.raw")
        mounted_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="vfat",
            mountpoints=("/run/media/op/BOOTSEL",),
            is_swap=False,
        )
        unmounted_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="vfat",
            mountpoints=(),
            is_swap=False,
        )
        disk_mounted = _disk_info_for_sparse(disk_path, children=(mounted_child,))
        disk_unmounted = _disk_info_for_sparse(disk_path, children=(unmounted_child,))

        is_unmounted = False
        unmount_cmds: list[list[str]] = []

        def _facts() -> list[Any]:
            return [disk_unmounted] if is_unmounted else [disk_mounted]

        def _fake_umount(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            nonlocal is_unmounted
            unmount_cmds.append(list(cmd))
            assert cmd[0] != "sudo", f"child must not call sudo umount: {cmd}"
            is_unmounted = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        parent_sudo_called = False

        def _forbid_parent_unmount(*_a: Any, **_kw: Any) -> Any:
            nonlocal parent_sudo_called
            parent_sudo_called = True
            raise AssertionError("parent must not invoke sudo umount separately")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            assert plan.unmount_desktop_mounts is True
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                unmount_runner=_fake_umount,
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            unmount_runner=_forbid_parent_unmount,
            _allow_sparse_file_for_tests=True,
        )
        assert not parent_sudo_called
        assert unmount_cmds == [["umount", "--all-targets", "/dev/sdb1"]]
        assert res.station_name == "Desk Mount Box"
        disk_path.unlink(missing_ok=True)

    def test_l2_child_keeps_oexcl_fd_open_across_clear_table_and_write_gpt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: clear_table and write_gpt write through the open O_EXCL fd without closing it."""
        from _provision import writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Oexcl Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "oexcl_gpt.raw")
        disk = _disk_info_for_sparse(disk_path)

        # Spy on table.clear_table and table.write_gpt: the child must NOT call path-opening
        # table.clear_table/write_gpt (which open without O_EXCL); it must use its own O_EXCL fd.
        from silvasonic_layout import table

        def _forbid_path_open(*_a: Any, **_kw: Any) -> None:
            raise AssertionError("child must write GPT/clear through its own O_EXCL fd")

        monkeypatch.setattr(table, "clear_table", _forbid_path_open)
        monkeypatch.setattr(table, "write_gpt", _forbid_path_open)

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        res = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            _allow_sparse_file_for_tests=True,
        )
        assert str(table.parse_gpt(disk_path).disk_guid) == res.gpt_guid
        disk_path.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "refusal_case",
        ["system_disk", "fixed_disk", "mounted", "too_small", "existing_station"],
    )
    def test_n5_end_to_end_refusal_and_skip_writes_disk(
        self, tmp_path: Path, refusal_case: str
    ) -> None:
        """R1/N5: every disk refusal stops write byte-for-byte; skipping that check writes disk."""
        from _provision import disks, writer, writer_child
        from silvasonic_layout import filesystems, table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("N5 Box",), with_fleet=False
        )
        size = 32 * 1000**3 if refusal_case == "too_small" else 64 * 1000**3
        disk_path = _make_sparse_disk(tmp_path / f"n5_{refusal_case}.raw", size_bytes=size)

        if refusal_case == "existing_station":
            layout = table.compute_layout(size)
            dp = layout.partition_by_label("data")
            src = tmp_path / "existing_src"
            (src / "identity").mkdir(parents=True)
            (src / "identity" / "station-id").write_text(f"{uuid.uuid4()}\n", encoding="utf-8")
            subprocess.run(
                filesystems.mke2fs_data_args(
                    disk_path,
                    source_dir=src,
                    offset_bytes=dp.offset_bytes(),
                    size_bytes=16 * 1024 * 1024,
                ),
                check=True,
                capture_output=True,
            )
            table.write_gpt(disk_path, layout, table.generate_gpt_identifiers())

        before = _sparse_disk_fingerprint(disk_path)
        if refusal_case == "system_disk":
            child = disks.DiskChild(
                path="/dev/sda1",
                name="sda1",
                node_type="part",
                fstype="swap",
                mountpoints=("[SWAP]",),
                is_swap=True,
            )
            disk = _disk_info_for_sparse(disk_path, children=(child,))
            expected_rule = disks.RULE_SYSTEM_DISK
            skip = frozenset({disks.RULE_SYSTEM_DISK})
        elif refusal_case == "fixed_disk":
            disk = _disk_info_for_sparse(disk_path, tran="sata", removable=False)
            expected_rule = disks.RULE_FIXED_DISK
            skip = frozenset({disks.RULE_FIXED_DISK})
        elif refusal_case == "mounted":
            child = disks.DiskChild(
                path="/dev/sdb1",
                name="sdb1",
                node_type="part",
                fstype="vfat",
                mountpoints=("/run/media/op/CARD",),
                is_swap=False,
            )
            disk = _disk_info_for_sparse(disk_path, children=(child,))
            expected_rule = disks.RULE_MOUNTED
            skip = frozenset({disks.RULE_MOUNTED})
        elif refusal_case == "too_small":
            disk = _disk_info_for_sparse(disk_path)
            expected_rule = disks.RULE_MIN_SIZE
            skip = frozenset({disks.RULE_MIN_SIZE})
        else:
            disk = _disk_info_for_sparse(disk_path)
            expected_rule = disks.RULE_STATION_DATA
            skip = frozenset({disks.RULE_STATION_DATA})

        if refusal_case == "mounted":
            # Mount refused by child when unmount is disabled (single-rule mounted refusal).
            def _child_no_unmount(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
                raw = json.loads(plan_path.read_text(encoding="utf-8"))
                raw["unmount_desktop_mounts"] = False
                plan = writer_child.WritePlan.from_dict(raw)
                return writer_child.execute_write_plan(
                    plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
                )

            with pytest.raises(disks.DiskRefusalError) as exc_refused:
                writer.write_station(
                    batch_file,
                    device=disk_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p: "y",
                    child_runner=_child_no_unmount,
                    _allow_sparse_file_for_tests=True,
                )
        else:
            with pytest.raises(disks.DiskRefusalError) as exc_refused:
                writer.write_station(
                    batch_file,
                    device=disk_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p: "y",
                    _allow_sparse_file_for_tests=True,
                )
        assert exc_refused.value.rule == expected_rule
        assert _sparse_disk_fingerprint(disk_path) == before

        # Skipping that SINGLE check sees the disk written (N5), including 32 GB when min_size
        # is skipped (layout uses 4.3 GiB data instead of refusing below 16 GiB).
        def _skip_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            raw = json.loads(plan_path.read_text(encoding="utf-8"))
            raw["unmount_desktop_mounts"] = False
            plan = writer_child.WritePlan.from_dict(raw)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _skip_checks_for_tests=skip,
            )

        res = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_skip_child,
            _allow_sparse_file_for_tests=True,
            _skip_checks_for_tests=skip,
        )
        assert _sparse_disk_fingerprint(disk_path) != before
        assert str(table.parse_gpt(disk_path).disk_guid) == res.gpt_guid

        disk_path.unlink(missing_ok=True)

    def test_m1a_child_self_checks_plan_identity_symlinks_oexcl_flock_cli_and_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1a & R3: child re-verifies every guard, identity field, symlink, O_EXCL/flock, CLI."""
        import fcntl
        import threading

        from _provision import batch, bundle_cache, disks, staging, writer, writer_child
        from _provision import secrets as prov_secrets
        from silvasonic_layout import table

        built, cache_dir, batch_file, _secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Child Guard Box",), with_fleet=False
        )
        spec, issues = batch.parse_and_validate_batch(batch_file)
        assert spec is not None and not issues
        prepared = bundle_cache.prepare_bundle_and_models(
            spec.bundle_path,
            expected_sha256=spec.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
        )
        gw = prov_secrets.GatewayLoginSecret(user="stationadmin", password_hash=CANARY_GW_HASH)
        wifi = prov_secrets.WifiSecret(ssid="BenchLabNet", psk=CANARY_WIFI_PSK)

        disk_path = _make_sparse_disk(tmp_path / "child_target.raw")
        other_path = _make_sparse_disk(tmp_path / "child_other.raw")
        link_path = tmp_path / "target_link"
        link_path.symlink_to(disk_path)
        before_fp = _sparse_disk_fingerprint(disk_path)
        before_other = _sparse_disk_fingerprint(other_path)

        with staging.stage_station(
            spec, spec.stations[0], prepared=prepared, gateway_login=gw, wifi=wifi
        ) as staged:
            good_disk = _disk_info_for_sparse(disk_path, model="Real Model", serial="REAL-SER-9")

            def _plan_for(d: Any, *, dev_path: Path | None = None) -> writer_child.WritePlan:
                return writer_child.WritePlan(
                    device_path=str(dev_path or d.path),
                    expected_real_path=d.real_path,
                    expected_model=d.model,
                    expected_serial=d.serial,
                    expected_size_bytes=d.size_bytes,
                    expected_st_rdev=d.st_rdev,
                    expected_st_ino=d.st_ino,
                    boot_img_path=str(prepared.boot_img_path),
                    boot_size_bytes=prepared.bundle_manifest.boot_size_bytes,
                    boot_sha256=prepared.bundle_manifest.boot_sha256,
                    root_img_path=str(prepared.root_img_path),
                    root_size_bytes=prepared.bundle_manifest.root_size_bytes,
                    root_sha256=prepared.bundle_manifest.root_sha256,
                    bootsel_dir=str(staged.bootsel_dir),
                    data_dir=str(staged.data_dir),
                    data_manifest=tuple(
                        writer_child.PlanManifestEntry(
                            rel_path=e.rel_path,
                            kind=e.kind,
                            uid=e.uid,
                            gid=e.gid,
                            mode=e.mode,
                        )
                        for e in staged.manifest.entries
                    ),
                    readback_files=writer._select_readback_files(staged.manifest),
                )

            # 1. Child refuses mismatched model, serial, and size individually.
            for field_name, bad_d in (
                (
                    "model",
                    _disk_info_for_sparse(disk_path, model="Other Model", serial="REAL-SER-9"),
                ),
                (
                    "serial",
                    _disk_info_for_sparse(disk_path, model="Real Model", serial="OTHER-SER"),
                ),
                (
                    "size",
                    disks.DiskInfo(
                        name=good_disk.name,
                        path=good_disk.path,
                        real_path=good_disk.real_path,
                        size_bytes=128 * 1000**3,
                        tran="usb",
                        removable=True,
                        disk_type="disk",
                        model=good_disk.model,
                        serial=good_disk.serial,
                        st_rdev=good_disk.st_rdev,
                        st_ino=good_disk.st_ino,
                        is_block_device=False,
                        is_regular_file=True,
                    ),
                ),
            ):
                with pytest.raises(disks.DiskRefusalError):
                    writer_child.execute_write_plan(
                        _plan_for(good_disk),
                        facts_reader=lambda bd=bad_d: [bd],
                        _allow_sparse_file_for_tests=True,
                    )
                assert _sparse_disk_fingerprint(disk_path) == before_fp, field_name

            # 2. Child repeats every refusal rule itself even with a matching plan!
            for want_rule, bad_d in (
                (
                    disks.RULE_SYSTEM_DISK,
                    _disk_info_for_sparse(
                        disk_path,
                        model="Real Model",
                        serial="REAL-SER-9",
                        children=(
                            disks.DiskChild(
                                path="/dev/sdb1",
                                name="sdb1",
                                node_type="part",
                                fstype="swap",
                                mountpoints=("[SWAP]",),
                                is_swap=True,
                            ),
                        ),
                    ),
                ),
                (
                    disks.RULE_FIXED_DISK,
                    _disk_info_for_sparse(
                        disk_path,
                        model="Real Model",
                        serial="REAL-SER-9",
                        tran="sata",
                        removable=False,
                    ),
                ),
                (
                    disks.RULE_MOUNTED,
                    _disk_info_for_sparse(
                        disk_path,
                        model="Real Model",
                        serial="REAL-SER-9",
                        children=(
                            disks.DiskChild(
                                path="/dev/sdb1",
                                name="sdb1",
                                node_type="part",
                                fstype="vfat",
                                mountpoints=("/run/media/op/CARD",),
                                is_swap=False,
                            ),
                        ),
                    ),
                ),
                (
                    disks.RULE_SERIAL,
                    _disk_info_for_sparse(disk_path, model="Real Model", serial=""),
                ),
                (
                    disks.RULE_NODE_TYPE,
                    _disk_info_for_sparse(
                        disk_path, model="Real Model", serial="REAL-SER-9", disk_type="part"
                    ),
                ),
            ):
                with pytest.raises(disks.DiskRefusalError) as exc_rule:
                    writer_child.execute_write_plan(
                        _plan_for(bad_d),
                        facts_reader=lambda bd=bad_d: [bd],
                        _allow_sparse_file_for_tests=True,
                    )
                assert exc_rule.value.rule == want_rule
                assert _sparse_disk_fingerprint(disk_path) == before_fp

            # 3a. Pre-open symlink swap caught by child BEFORE facts_reader or any write.
            link_disk = _disk_info_for_sparse(link_path, model="Real Model", serial="REAL-SER-9")
            link_plan = _plan_for(link_disk, dev_path=link_path)
            link_path.unlink()
            link_path.symlink_to(other_path)
            facts_called = 0

            def _must_not_read_facts() -> list[Any]:
                nonlocal facts_called
                facts_called += 1
                return [link_disk]

            with pytest.raises(disks.DiskRefusalError) as exc_sym1:
                writer_child.execute_write_plan(
                    link_plan,
                    facts_reader=_must_not_read_facts,
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_sym1.value.rule == disks.RULE_NODE_TYPE
            assert facts_called == 0
            assert _sparse_disk_fingerprint(disk_path) == before_fp
            assert _sparse_disk_fingerprint(other_path) == before_other

            # 3b. Post-open TOCTOU symlink swap (swapped right after facts_reader) caught!
            link_path.unlink()
            link_path.symlink_to(disk_path)

            def _swap_during_facts() -> list[Any]:
                # Initial verify_symlink_unchanged already ran; swap symlink before post-open check!
                link_path.unlink()
                link_path.symlink_to(other_path)
                return [link_disk]

            with pytest.raises(disks.DiskRefusalError) as exc_sym2:
                writer_child.execute_write_plan(
                    link_plan,
                    facts_reader=_swap_during_facts,
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_sym2.value.rule == disks.RULE_NODE_TYPE
            assert _sparse_disk_fingerprint(disk_path) == before_fp
            assert _sparse_disk_fingerprint(other_path) == before_other

            # 4. Real valid plan passed to writer_child.py CLI refuses sparse file with [node_type]!
            real_plan_path = staged.root_dir / "real-cli-plan.json"
            writer_child.save_write_plan(_plan_for(good_disk), real_plan_path)
            env = dict(os.environ)
            env["SILVASONIC_PROVISION_ALLOW_SPARSE"] = "1"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(PROVISION_DIR / "_provision" / "writer_child.py"),
                    "--plan",
                    str(real_plan_path),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            assert cli_proc.returncode != 0
            assert "node_type" in cli_proc.stderr or "not a block device" in cli_proc.stderr
            assert _sparse_disk_fingerprint(disk_path) == before_fp

            # 5. Child opens with O_EXCL | O_NOFOLLOW and flock LOCK_EX | LOCK_NB (blocking rivals).
            seen_open_flags: list[int] = []
            seen_flock_ops: list[int] = []
            real_os_open = os.open
            real_flock = fcntl.flock

            def _spy_open(p: Any, flags: int, *a: Any, **kw: Any) -> int:
                if str(p) == good_disk.real_path and (flags & os.O_RDWR):
                    seen_open_flags.append(flags)
                return real_os_open(p, flags, *a, **kw)

            def _spy_flock(fd: int, op: int) -> None:
                seen_flock_ops.append(op)
                real_flock(fd, op)

            with monkeypatch.context() as mp:
                mp.setattr(os, "open", _spy_open)
                mp.setattr(fcntl, "flock", _spy_flock)
                # Hold lock in child and verify a second OS process gets refused as "busy".
                entered = threading.Event()
                release = threading.Event()

                def _hold_hook(pt: str) -> None:
                    if pt == "after_bootsel":
                        entered.set()
                        release.wait(30)

                rival_out: list[str] = []

                def _run_rival() -> None:
                    entered.wait(30)
                    rival_code = (
                        f"import sys; from pathlib import Path; "
                        f"sys.path.insert(0, {str(PROVISION_DIR)!r}); "
                        f"sys.path.insert(0, {str(LAYOUT_DIR)!r}); "
                        f"from _provision import disks, writer_child; "
                        f"p = Path({str(disk_path)!r}); st = p.stat(); "
                        f"d = disks.DiskInfo(name='sdb', path=str(p), real_path=str(p.resolve()), "
                        f"size_bytes=st.st_size, tran='usb', removable=True, disk_type='disk', "
                        f"model='Real Model', serial='REAL-SER-9', st_rdev=st.st_rdev, "
                        f"st_ino=st.st_ino, is_block_device=False, is_regular_file=True); "
                        f"plan = writer_child.load_write_plan(Path({str(real_plan_path)!r})); "
                        f"writer_child.execute_write_plan("
                        f"plan, facts_reader=lambda: [d], _allow_sparse_file_for_tests=True)"
                    )
                    pr = subprocess.run(
                        [sys.executable, "-c", rival_code],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    rival_out.append(pr.stderr)
                    release.set()

                t = threading.Thread(target=_run_rival)
                t.start()
                writer_child.execute_write_plan(
                    _plan_for(good_disk),
                    facts_reader=lambda: [good_disk],
                    _allow_sparse_file_for_tests=True,
                    _step_hook=_hold_hook,
                )
                t.join(30)

            assert any(f & os.O_EXCL and f & os.O_NOFOLLOW for f in seen_open_flags)
            assert any(op == (fcntl.LOCK_EX | fcntl.LOCK_NB) for op in seen_flock_ops)
            assert rival_out and "busy" in rival_out[0].lower()

            # 6. R3: run child as a separate unprivileged OS subprocess on a sparse file.
            sub_disk_path = _make_sparse_disk(tmp_path / "sub_child.raw")
            sub_disk = _disk_info_for_sparse(sub_disk_path, model="Sub Model", serial="SUB-SER-1")
            sub_plan_path = staged.root_dir / "sub-child-plan.json"
            writer_child.save_write_plan(_plan_for(sub_disk), sub_plan_path)
            sub_code = (
                f"import json, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(PROVISION_DIR)!r}); "
                f"sys.path.insert(0, {str(LAYOUT_DIR)!r}); "
                f"from _provision import disks, writer_child; "
                f"p = Path({str(sub_disk_path)!r}); st = p.stat(); "
                f"d = disks.DiskInfo(name='sdb', path=str(p), real_path=str(p.resolve()), "
                f"size_bytes=st.st_size, tran='usb', removable=True, disk_type='disk', "
                f"model='Sub Model', serial='SUB-SER-1', st_rdev=st.st_rdev, "
                f"st_ino=st.st_ino, is_block_device=False, is_regular_file=True); "
                f"plan = writer_child.load_write_plan(Path({str(sub_plan_path)!r})); "
                f"res = writer_child.execute_write_plan("
                f"plan, facts_reader=lambda: [d], _allow_sparse_file_for_tests=True); "
                f"print(json.dumps(res.to_dict()))"
            )
            sub_proc = subprocess.run(
                [sys.executable, "-c", sub_code],
                capture_output=True,
                text=True,
                check=False,
            )
            assert sub_proc.returncode == 0, sub_proc.stderr
            sub_res = json.loads(sub_proc.stdout)
            assert str(table.parse_gpt(sub_disk_path).disk_guid) == sub_res["gpt_guid"]
            sub_disk_path.unlink(missing_ok=True)

        disk_path.unlink(missing_ok=True)
        other_path.unlink(missing_ok=True)

    def test_m1c_write_refuses_wrong_bundle_written_station_and_foreign_ledger_r1(
        self, tmp_path: Path
    ) -> None:
        """R1/M1c: wrong bundle, already-written station, and foreign batch.id leave disk clean."""
        from _provision import bundle_cache, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Alpha One", "Beta Two"), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "m1c.raw")
        before = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path)

        # 1. Wrong bundle (wrong expected SHA-256) -> refused before touching disk.
        bad_batch = tmp_path / "bad_bundle.toml"
        bad_batch.write_text(
            batch_file.read_text(encoding="utf-8").replace(built.bundle_sha256, "0" * 64),
            encoding="utf-8",
        )
        with pytest.raises(bundle_cache.BundleCheckError):
            writer.write_station(
                bad_batch,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before

        # 2. Foreign batch.id in ledger -> refused before touching disk.
        lp = ledger.ledger_path_for_batch(batch_file)
        ledger.append_event(
            lp,
            ledger.LedgerEvent(
                event="written",
                batch_id="other-batch",
                station_id=str(uuid.uuid4()),
                name="Someone",
                host="silvasonic-someone",
            ),
        )
        with pytest.raises(ledger.LedgerError, match="belongs to batch"):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before
        lp.unlink()

        # 3. Write "Alpha One", then requesting --station "Alpha One" again is refused (no clone!).
        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        writer.write_station(
            batch_file,
            station_name="Alpha One",
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        disk2_path = _make_sparse_disk(tmp_path / "m1c_second.raw")
        before2 = _sparse_disk_fingerprint(disk2_path)
        disk2 = _disk_info_for_sparse(disk2_path, serial="CARD-SER-002")
        with pytest.raises(ledger.LedgerError, match="already written"):
            writer.write_station(
                batch_file,
                station_name="Alpha One",
                device=disk2_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk2],
                confirm_fn=lambda _p: "y",
                child_runner=_ok_child,
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk2_path) == before2

        disk_path.unlink(missing_ok=True)
        disk2_path.unlink(missing_ok=True)

    def test_l6_cli_write_human_json_and_redacted_error_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """L6: provision.py write CLI formats human label, --json output, and exit 1 on errors."""
        import provision
        from _provision import writer

        fake_result = writer.ProvisionedMediumResult(
            batch_id="spring-2027",
            station_id="01950000-0000-7000-8000-000000abcdef",
            station_name="Meadow North",
            host="silvasonic-meadow-north",
            device_path="/dev/sdb",
            gpt_guid="11111111-2222-4333-8444-555555555555",
            bundle_release="0.14.0+12345678",
            token_id="22222222-3333-4444-8555-666666666666",
            token_prefix="sft_abcd",
            token_status="minted",
            ssh_host_key_fingerprints={"ed25519": "SHA256:fakefp123"},
            total_bytes=4096,
            total_seconds=1.2,
        )
        monkeypatch.setattr(writer, "write_station", lambda *_a, **_kw: fake_result)

        # 1. Human output
        rc1 = provision.main(["write", str(tmp_path / "b.toml")])
        assert rc1 == 0
        out1 = capsys.readouterr().out
        assert "Label: Meadow North | silvasonic-meadow-north | abcdef" in out1
        assert "11111111-2222-4333-8444-555555555555" in out1
        assert "SHA256:fakefp123" in out1

        # 2. JSON output
        rc2 = provision.main(["write", str(tmp_path / "b.toml"), "--json"])
        assert rc2 == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["station_id"] == fake_result.station_id
        assert doc["short_id"] == "abcdef"
        assert doc["gpt_guid"] == fake_result.gpt_guid

        # 3. Error maps to exit status 1 and scrubs inline secrets.
        def _fail(*_a: Any, **_kw: Any) -> Any:
            raise writer.WriteError(f"boom with {CANARY_GW_HASH}")

        monkeypatch.setattr(writer, "write_station", _fail)
        rc3 = provision.main(["write", str(tmp_path / "b.toml")])
        assert rc3 == 1
        err3 = capsys.readouterr().err
        assert "boom" in err3
        assert CANARY_GW_HASH not in err3

    @pytest.mark.parametrize("answer", ["n", "", "no", "WRONG-SERIAL"])
    def test_h1_r2_wipe_declined_on_non_station_disk_refuses_without_writing(
        self, tmp_path: Path, answer: str
    ) -> None:
        """Review 2 H1: --wipe on a non-station disk refuses any non-matching answer."""
        from _provision import disks, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Wipe Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / f"foreign_{answer or 'empty'}.raw")
        fd = os.open(str(disk_path), os.O_RDWR)
        try:
            os.pwrite(fd, b"USER-DATA-BLOCK" * 64, 1024 * 1024)
            os.pwrite(fd, b"MORE-USER-DATA" * 64, 1024**3)
        finally:
            os.close(fd)
        before_fp = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path, serial="FOREIGN-SER-7")

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        with pytest.raises((disks.DiskRefusalError, writer.WriteAbortedError)):
            writer.write_station(
                batch_file,
                device=disk_path,
                wipe=True,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: answer,
                child_runner=_ok_child,
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(disk_path) == before_fp
        lp = ledger.ledger_path_for_batch(batch_file)
        assert not lp.exists() or ledger.read_ledger(lp) == []
        disk_path.unlink(missing_ok=True)

    def test_h1_r2_wipe_declined_on_resumed_disk_and_child_rejects_mismatched_wipe_serial(
        self, tmp_path: Path
    ) -> None:
        """Review 2 H1: --wipe also requires exact serial on resumed disk and in the child."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Resume Wipe",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "resume_wipe.raw")
        disk = _disk_info_for_sparse(disk_path, serial="RES-SER-42")

        class _KillAfterGpt(BaseException):
            pass

        def _kill_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _step_hook=lambda pt: (
                    (_ for _ in ()).throw(_KillAfterGpt(pt)) if pt == "after_gpt" else None
                ),
            )

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        with pytest.raises(_KillAfterGpt):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_kill_child,
                _allow_sparse_file_for_tests=True,
            )
        before_retry_fp = _sparse_disk_fingerprint(disk_path)

        # Declining --wipe on the resumed station medium MUST refuse and leave disk unchanged.
        for bad_ans in ("n", "", "WRONG"):
            with pytest.raises((disks.DiskRefusalError, writer.WriteAbortedError)):
                writer.write_station(
                    batch_file,
                    device=disk_path,
                    wipe=True,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    facts_reader=lambda: [disk],
                    confirm_fn=lambda _p, ans=bad_ans: ans,
                    child_runner=_ok_child,
                    _allow_sparse_file_for_tests=True,
                )
            assert _sparse_disk_fingerprint(disk_path) == before_retry_fp

        # Child directly refuses a WritePlan with wipe=True and wrong confirmed_wipe_serial.
        blank_path = _make_sparse_disk(tmp_path / "child_wipe.raw")
        blank_before = _sparse_disk_fingerprint(blank_path)
        blank_disk = _disk_info_for_sparse(blank_path, serial="CHILD-SER-9")
        bad_plan = writer_child.WritePlan(
            device_path=str(blank_path),
            expected_real_path=str(blank_path.resolve()),
            expected_model=blank_disk.model,
            expected_serial=blank_disk.serial,
            expected_size_bytes=blank_disk.size_bytes,
            expected_st_rdev=blank_disk.st_rdev,
            expected_st_ino=blank_disk.st_ino,
            boot_img_path=str(tmp_path / "boot.img"),
            boot_size_bytes=4096,
            boot_sha256="0" * 64,
            root_img_path=str(tmp_path / "root.img"),
            root_size_bytes=4096,
            root_sha256="0" * 64,
            bootsel_dir=str(tmp_path),
            data_dir=str(tmp_path),
            data_manifest=(),
            readback_files=(),
            wipe=True,
            confirmed_wipe_serial="WRONG",
        )
        with pytest.raises(disks.DiskRefusalError) as exc_child:
            writer_child.execute_write_plan(
                bad_plan,
                facts_reader=lambda: [blank_disk],
                _allow_sparse_file_for_tests=True,
            )
        assert exc_child.value.rule == disks.RULE_STATION_DATA
        assert _sparse_disk_fingerprint(blank_path) == blank_before

        # Positive case: typing the exact serial with --wipe completes the write.
        res_ok = writer.write_station(
            batch_file,
            device=disk_path,
            wipe=True,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "RES-SER-42",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        assert res_ok.station_name == "Resume Wipe"
        disk_path.unlink(missing_ok=True)
        blank_path.unlink(missing_ok=True)

    def test_m1_r2_stock_workstation_permission_denied_defers_to_root_child_while_eio_fails_closed(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """chief_2 #1: root --inspect reads 0660 disks before prompt; EIO fails closed."""
        import errno
        import stat

        from _provision import disks, ledger, writer, writer_child
        from silvasonic_layout import table

        from tests.unit.test_provision_disks import _create_station_gpt_disk

        if os.geteuid() == 0:
            pytest.skip("requires unprivileged user")

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Blank Stock", "Station Stock")
        )

        # 1. Blank chmod-0 disk readable by root --inspect & child: writes cleanly!
        blank_path = _make_sparse_disk(tmp_path / "stock_blank.raw")
        blank_disk = _disk_info_for_sparse(blank_path, serial="STOCK-BLANK-1")
        blank_path.chmod(0)
        prompts_blank: list[str] = []

        def _root_inspect_blank(dev: Path, **_kw: Any) -> writer_child.DiskInspection:
            blank_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            try:
                return writer_child.inspect_target_disk(
                    dev, facts_reader=lambda: [blank_disk], _allow_sparse_file_for_tests=True
                )
            finally:
                blank_path.chmod(0)

        def _root_child_blank(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            blank_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [blank_disk], _allow_sparse_file_for_tests=True
            )

        try:
            res_blank = writer.write_station(
                batch_file,
                station_name="Blank Stock",
                device=blank_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [blank_disk],
                inspector_runner=_root_inspect_blank,
                confirm_fn=lambda p: (prompts_blank.append(p), "y")[1],
                child_runner=_root_child_blank,
                _allow_sparse_file_for_tests=True,
            )
            assert res_blank.station_name == "Blank Stock"
            assert len(prompts_blank) == 1
            assert "Contents:" in prompts_blank[0]
            assert "blank" in prompts_blank[0].lower()
            parsed = table.parse_gpt(blank_path)
            assert str(parsed.disk_guid) == res_blank.gpt_guid
        finally:
            blank_path.chmod(0o600)
            blank_path.unlink(missing_ok=True)

        # 2. Existing station disk unreadable by operator: root --inspect refuses BEFORE prompt,
        #    fleet registration, token minting, or ledger!
        st_path = _create_station_gpt_disk(
            tmp_path / "stock_station.raw",
            station_id=str(uuid.uuid4()),
            recording_file=("silvasonic/recorder/mic0/seg.flac", b"fLaC"),
        )
        before_st_fp = _sparse_disk_fingerprint(st_path)
        st_disk = _disk_info_for_sparse(st_path, serial="STOCK-STAT-2")
        st_path.chmod(0)
        prompts_st: list[str] = []
        child_ran = False

        def _root_inspect_station(dev: Path, **_kw: Any) -> writer_child.DiskInspection:
            st_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            try:
                return writer_child.inspect_target_disk(
                    dev, facts_reader=lambda: [st_disk], _allow_sparse_file_for_tests=True
                )
            finally:
                st_path.chmod(0)

        def _root_child_station(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            nonlocal child_ran
            child_ran = True
            st_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [st_disk], _allow_sparse_file_for_tests=True
            )

        try:
            with pytest.raises(disks.DiskRefusalError) as exc_st:
                writer.write_station(
                    batch_file,
                    station_name="Station Stock",
                    device=st_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    fleet_admin_url="https://fleet-admin.example.invalid",
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [st_disk],
                    inspector_runner=_root_inspect_station,
                    confirm_fn=lambda p: (prompts_st.append(p), "y")[1],
                    child_runner=_root_child_station,
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_st.value.rule == disks.RULE_STATION_DATA
            assert child_ran is False
            assert prompts_st == []
            st_path.chmod(0o600)
            assert _sparse_disk_fingerprint(st_path) == before_st_fp
            toks = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
            assert [t["station_id"] for t in toks] == [res_blank.station_id]
        finally:
            st_path.chmod(0o600)
            st_path.unlink(missing_ok=True)

        # 3. Non-permission EIO fails closed BEFORE prompt, fleet, or ledger!
        eio_path = _make_sparse_disk(tmp_path / "eio_disk.raw")
        eio_disk = _disk_info_for_sparse(eio_path, serial="STOCK-EIO-3")
        asked_eio: list[str] = []

        def _raise_eio(_p: Path, **_kw: Any) -> disks.ExistingStationProbe:
            return disks.ExistingStationProbe(
                has_six_labels=False,
                unreadable_io_error=True,
                probe_error=f"cannot read {eio_path} (Input/output error)",
            )

        with monkeypatch.context() as mp:
            mp.setattr(disks, "probe_existing_station_data", _raise_eio)
            with pytest.raises(disks.DiskRefusalError) as exc_eio:
                writer.write_station(
                    batch_file,
                    station_name="Station Stock",
                    device=eio_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    facts_reader=lambda: [eio_disk],
                    confirm_fn=lambda p: (asked_eio.append(p), "y")[1],
                    _allow_sparse_file_for_tests=True,
                )
        assert exc_eio.value.rule == disks.RULE_STATION_DATA
        assert asked_eio == []
        _ = errno.EIO
        lp = ledger.ledger_path_for_batch(batch_file)
        assert [e.name for e in ledger.read_ledger(lp) if e.event == "written"] == ["Blank Stock"]
        eio_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("named", [False, True])
    @pytest.mark.parametrize("dead_pid", [False, True])
    def test_m2a_stop_inside_record_write_started_recovers_with_one_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        named: bool,
        dead_pid: bool,
    ) -> None:
        """Review 2 M2a: crash inside record_write_started (after PUT/POST) recovers via claim."""
        from _provision import ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Window Box",)
        )
        disk_path = _make_sparse_disk(tmp_path / f"h1w_{named}_{dead_pid}.raw")
        disk = _disk_info_for_sparse(disk_path, serial="WIN-SER-1")

        class _KillBeforeStarted(BaseException):
            pass

        def _boom(*_a: Any, **_k: Any) -> Any:
            raise _KillBeforeStarted("killed before started line")

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        common: dict[str, Any] = {
            "device": disk_path,
            "station_name": "Window Box" if named else None,
            "keyring_path": built.keyring_path,
            "cache_dir": cache_dir,
            "secret_command": [str(secret_helper)],
            "fleet_admin_url": "https://fleet-admin.example.invalid",
            "fleet_transport": _asgi_transport(real_fleet_client),
            "facts_reader": lambda: [disk],
            "confirm_fn": lambda _p: "y",
            "child_runner": _ok_child,
            "_allow_sparse_file_for_tests": True,
        }
        with monkeypatch.context() as mp:
            mp.setattr(ledger, "record_write_started", _boom)
            with pytest.raises(_KillBeforeStarted):
                writer.write_station(batch_file, **common)

        lp = ledger.ledger_path_for_batch(batch_file)
        assert not lp.exists() or ledger.read_ledger(lp) == []
        # Under Review 4 L2, a failure recording `started` immediately revokes the freshly
        # minted token while preserving the registered station_id in .claims.json for retry.
        toks1 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert toks1 == []
        prepared_stations = real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()[
            "items"
        ]
        assert len(prepared_stations) == 1
        sid1 = prepared_stations[0]["id"]

        claims_file = ledger._claims_path_for_ledger(lp)
        claims = json.loads(claims_file.read_text(encoding="utf-8"))
        assert claims["Window Box"]["station_id"] == sid1
        if dead_pid:
            short = subprocess.Popen([sys.executable, "-c", "pass"])
            short.wait(timeout=10)
            claims["Window Box"]["pid"] = short.pid
            claims["Window Box"]["starttime"] = None
            claims_file.write_text(json.dumps(claims), encoding="utf-8")

        res2 = writer.write_station(batch_file, **common)
        assert res2.station_id == sid1
        toks2 = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(toks2) == 1 and toks2[0]["id"] == res2.token_id
        disk_path.unlink(missing_ok=True)

    def test_m2d_child_revalidates_unmount_rejects_oversized_image_releases_claim_and_redacts(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M2d: kills A07 (lingering mount), A16 (claim release), A21 (oversize), A23."""
        from _provision import disks, ledger, writer, writer_child
        from _provision import secrets as prov_secrets

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Check Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "m2d.raw")
        before_fp = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path, serial="M2D-SER-1")

        # 1. A16: declined confirmation releases the claim in .claims.json!
        with pytest.raises(writer.WriteAbortedError):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "n",
                _allow_sparse_file_for_tests=True,
            )
        lp = ledger.ledger_path_for_batch(batch_file)
        claims_file = ledger._claims_path_for_ledger(lp)
        if claims_file.exists():
            assert json.loads(claims_file.read_text(encoding="utf-8")) == {}

        # 2. A07: desktop mount still present after umount MUST be refused by child!
        mounted_disk = _disk_info_for_sparse(
            disk_path,
            serial="M2D-SER-1",
            children=(
                disks.DiskChild(
                    name="sdb1",
                    path="/dev/sdb1",
                    node_type="part",
                    fstype="vfat",
                    is_swap=False,
                    mountpoints=("/run/media/op/STUCK",),
                ),
            ),
        )
        unmount_calls: list[list[str]] = []

        def _noop_umount(cmd: Any, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            unmount_calls.append(list(cmd))
            return subprocess.CompletedProcess(list(cmd), 0, b"", b"")

        plan_mounted = writer_child.WritePlan(
            device_path=str(disk_path),
            expected_real_path=str(disk_path.resolve()),
            expected_model=mounted_disk.model,
            expected_serial=mounted_disk.serial,
            expected_size_bytes=mounted_disk.size_bytes,
            expected_st_rdev=mounted_disk.st_rdev,
            expected_st_ino=mounted_disk.st_ino,
            boot_img_path=str(tmp_path / "boot.img"),
            boot_size_bytes=4096,
            boot_sha256="0" * 64,
            root_img_path=str(tmp_path / "root.img"),
            root_size_bytes=4096,
            root_sha256="0" * 64,
            bootsel_dir=str(tmp_path),
            data_dir=str(tmp_path),
            data_manifest=(),
            readback_files=(),
            unmount_desktop_mounts=True,
        )
        with pytest.raises(disks.DiskRefusalError) as exc_stuck:
            writer_child.execute_write_plan(
                plan_mounted,
                facts_reader=lambda: [mounted_disk],
                unmount_runner=_noop_umount,
                _allow_sparse_file_for_tests=True,
            )
        assert exc_stuck.value.rule == disks.RULE_MOUNTED
        assert unmount_calls
        assert _sparse_disk_fingerprint(disk_path) == before_fp

        # 3. A21: slot image larger than its partition is refused by child!
        ab_dir = tmp_path / "ab"
        ab_dir.mkdir()
        (ab_dir / "autoboot.txt").write_bytes(b"[all]\nboot_partition=3\n")
        oversize_plan = writer_child.WritePlan(
            device_path=str(disk_path),
            expected_real_path=str(disk_path.resolve()),
            expected_model=disk.model,
            expected_serial=disk.serial,
            expected_size_bytes=disk.size_bytes,
            expected_st_rdev=disk.st_rdev,
            expected_st_ino=disk.st_ino,
            boot_img_path=str(tmp_path / "boot.img"),
            boot_size_bytes=600 * 1024 * 1024,  # exceeds 512 MiB boot-a partition
            boot_sha256="0" * 64,
            root_img_path=str(tmp_path / "root.img"),
            root_size_bytes=4096,
            root_sha256="0" * 64,
            bootsel_dir=str(ab_dir),
            data_dir=str(tmp_path),
            data_manifest=(),
            readback_files=(),
        )
        with pytest.raises(writer_child.WriterChildError, match="exceeds partition"):
            writer_child.execute_write_plan(
                oversize_plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
            )

        # 4. A23: redactor handed to record_write_started refuses a secret substring in host!
        secret_host_helper = tmp_path / "secret-host.py"
        secret_host_helper.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "kind = sys.argv[1]\n"
            "if kind == 'gateway_login':\n"
            "    print(json.dumps({'user': 'op', 'password_hash': "
            f"{CANARY_GW_HASH!r}}}))\n"
            "else:\n"
            "    print(json.dumps({'ssid': 'net', 'psk': 'check-box'}))\n",
            encoding="utf-8",
        )
        secret_host_helper.chmod(0o755)
        fresh_disk = _make_sparse_disk(tmp_path / "m2d_redact.raw")
        fresh_info = _disk_info_for_sparse(fresh_disk, serial="M2D-SER-2")
        with pytest.raises(prov_secrets.SecretLeakError, match="secret"):
            writer.write_station(
                batch_file,
                device=fresh_disk,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_host_helper)],
                facts_reader=lambda: [fresh_info],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )

        disk_path.unlink(missing_ok=True)
        fresh_disk.unlink(missing_ok=True)

    def test_l2_writer_child_contains_no_test_fault_injection(self) -> None:
        """Review 2 L2: root-privileged writer_child.py carries no _seeded_fault_for_tests."""
        wc_src = (PROVISION_DIR / "_provision" / "writer_child.py").read_text(encoding="utf-8")
        assert "_seeded_fault_for_tests" not in wc_src

    def test_l1_r2_retry_on_different_medium_warns_about_prior_serial(self, tmp_path: Path) -> None:
        """Review 2 L1: retrying a started station onto a different medium warns clearly."""
        from _provision import writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Twin Guard",), with_fleet=False
        )
        c1_path = _make_sparse_disk(tmp_path / "l1_c1.raw")
        c2_path = _make_sparse_disk(tmp_path / "l1_c2.raw")
        d1 = _disk_info_for_sparse(c1_path, serial="CARD-FIRST-1")
        d2 = _disk_info_for_sparse(c2_path, serial="CARD-SECOND-2")

        class _KillAfterGpt(BaseException):
            pass

        def _kill_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1],
                _allow_sparse_file_for_tests=True,
                _step_hook=lambda pt: (
                    (_ for _ in ()).throw(_KillAfterGpt(pt)) if pt == "after_gpt" else None
                ),
            )

        def _ok_child_d2(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [d2], _allow_sparse_file_for_tests=True
            )

        with pytest.raises(_KillAfterGpt):
            writer.write_station(
                batch_file,
                device=c1_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [d1],
                confirm_fn=lambda _p: "y",
                child_runner=_kill_child,
                _allow_sparse_file_for_tests=True,
            )

        prompts: list[str] = []
        progress: list[str] = []
        writer.write_station(
            batch_file,
            device=c2_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [d2],
            confirm_fn=lambda p: (prompts.append(p), "y")[1],
            progress_fn=progress.append,
            child_runner=_ok_child_d2,
            _allow_sparse_file_for_tests=True,
        )
        assert len(prompts) == 1
        assert "CARD-FIRST-1" in prompts[0]
        assert "CARD-SECOND-2" in prompts[0]
        assert any("CARD-FIRST-1" in line for line in progress)
        c1_path.unlink(missing_ok=True)
        c2_path.unlink(missing_ok=True)

    def test_l3_r2_offline_retry_after_minted_token_warns_about_unrevoked_token(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """Review 2 L3: offline retry after minted token warns naming the unrevoked token ID."""
        from _provision import fleet_client, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Offline Retry",)
        )
        disk_path = _make_sparse_disk(tmp_path / "l3_retry.raw")
        disk = _disk_info_for_sparse(disk_path, serial="L3-SER-1")

        class _KillEarly(BaseException):
            pass

        def _kill_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _step_hook=lambda pt: (
                    (_ for _ in ()).throw(_KillEarly(pt)) if pt == "after_clear_table" else None
                ),
            )

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        with pytest.raises(_KillEarly):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_kill_child,
                _allow_sparse_file_for_tests=True,
            )

        first_events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        prior_tid = first_events[0].token_id
        assert prior_tid is not None

        def _down_transport(*_a: Any, **_k: Any) -> Any:
            raise fleet_client.FleetUnavailableError("connection refused")

        progress: list[str] = []
        res2 = writer.write_station(
            batch_file,
            device=disk_path,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_down_transport,
            facts_reader=lambda: [disk],
            confirm_fn=lambda _p: "y",
            progress_fn=progress.append,
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.token_status == "pending"
        assert any(prior_tid in line and "revoke" in line.lower() for line in progress)
        disk_path.unlink(missing_ok=True)

    def test_r3_l1_real_sudo_path_child_refusal_raises_disk_refusal_and_revokes_token(
        self,
        tmp_path: Path,
        real_fleet_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Review 3 L1: child refusal behind sudo surfaces as DiskRefusalError and revokes token."""
        from _provision import disks, writer

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Sudo Refusal",)
        )
        disk_path = _make_sparse_disk(tmp_path / "r3_sudo_refusal.raw")
        before_fp = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path, serial="SUDO-REF-1")

        # Stand-in sudo that execs the real writer_child.py main() unprivileged (which refuses
        # sparse files with RULE_NODE_TYPE because _allow_sparse_file_for_tests is always False).
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_sudo = fake_bin / "sudo"
        fake_sudo.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
        fake_sudo.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        with pytest.raises(disks.DiskRefusalError) as exc:
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )
        assert exc.value.rule == disks.RULE_NODE_TYPE
        assert _sparse_disk_fingerprint(disk_path) == before_fp
        toks = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert toks == []
        disk_path.unlink(missing_ok=True)

    def test_r3_m1_retry_after_refused_station_disk_does_not_warn_to_wipe_it(
        self, tmp_path: Path
    ) -> None:
        """Review 3 M1: a medium refused untouched by root child is never named as prior medium."""
        from _provision import disks, writer, writer_child

        from tests.unit.test_provision_disks import _create_station_gpt_disk

        if os.geteuid() == 0:
            pytest.skip("requires unprivileged user")

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Bench One", "Bench Two"), with_fleet=False
        )
        st_path = _create_station_gpt_disk(
            tmp_path / "old_station.raw",
            station_id=str(uuid.uuid4()),
            recording_file=("silvasonic/recorder/mic0/seg.flac", b"fLaC"),
        )
        before_st = _sparse_disk_fingerprint(st_path)
        st_disk = _disk_info_for_sparse(st_path, serial="OLD-STATION-SSD")

        def _stale_blank_inspector(_dev: Path, **_kw: Any) -> writer_child.DiskInspection:
            # Simulate a TOCTOU swap: --inspect saw blank, then the writing child sees the
            # existing station medium and refuses AFTER `started` was written!
            return writer_child.DiskInspection(
                disk=st_disk,
                all_disks=(st_disk,),
                station_probe=disks.ExistingStationProbe(has_six_labels=False),
                contents_summary="blank",
            )

        def _root_child_st(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [st_disk], _allow_sparse_file_for_tests=True
            )

        common: dict[str, Any] = {
            "keyring_path": built.keyring_path,
            "cache_dir": cache_dir,
            "secret_command": [str(secret_helper)],
            "_allow_sparse_file_for_tests": True,
        }
        with pytest.raises(disks.DiskRefusalError) as exc_st:
            writer.write_station(
                batch_file,
                station_name="Bench One",
                device=st_path,
                facts_reader=lambda: [st_disk],
                inspector_runner=_stale_blank_inspector,
                confirm_fn=lambda _p: "y",
                child_runner=_root_child_st,
                **common,
            )
        assert exc_st.value.rule == disks.RULE_STATION_DATA
        assert _sparse_disk_fingerprint(st_path) == before_st

        # Retry Bench One on a blank disk -> MUST NOT warn about OLD-STATION-SSD!
        blank_path = _make_sparse_disk(tmp_path / "blank_one.raw")
        blank_disk = _disk_info_for_sparse(blank_path, serial="NEW-BLANK-CARD")
        prompts1: list[str] = []
        progress1: list[str] = []

        def _ok_child_blank(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [blank_disk], _allow_sparse_file_for_tests=True
            )

        writer.write_station(
            batch_file,
            station_name="Bench One",
            device=blank_path,
            facts_reader=lambda: [blank_disk],
            confirm_fn=lambda p: (prompts1.append(p), "y")[1],
            progress_fn=progress1.append,
            child_runner=_ok_child_blank,
            **common,
        )
        assert len(prompts1) == 1
        assert "OLD-STATION-SSD" not in prompts1[0]
        assert not any("OLD-STATION-SSD" in line for line in progress1)

        # Case 2: Bench Two genuinely interrupted at after_gpt on REAL-HALF-1, THEN accidentally
        # hits refused OLD-STATION-SSD, THEN retries on BLANK-2 -> MUST still warn about
        # REAL-HALF-1 and MUST NOT mention OLD-STATION-SSD!
        half_path = _make_sparse_disk(tmp_path / "half_two.raw")
        half_disk = _disk_info_for_sparse(half_path, serial="REAL-HALF-1")

        class _KillAfterGpt(BaseException):
            pass

        def _kill_half(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [half_disk],
                _allow_sparse_file_for_tests=True,
                _step_hook=lambda pt: (
                    (_ for _ in ()).throw(_KillAfterGpt(pt)) if pt == "after_gpt" else None
                ),
            )

        with pytest.raises(_KillAfterGpt):
            writer.write_station(
                batch_file,
                station_name="Bench Two",
                device=half_path,
                facts_reader=lambda: [half_disk],
                confirm_fn=lambda _p: "y",
                child_runner=_kill_half,
                **common,
            )

        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch_file,
                station_name="Bench Two",
                device=st_path,
                facts_reader=lambda: [st_disk],
                inspector_runner=_stale_blank_inspector,
                confirm_fn=lambda _p: "y",
                child_runner=_root_child_st,
                **common,
            )

        blank2_path = _make_sparse_disk(tmp_path / "blank_two.raw")
        blank2_disk = _disk_info_for_sparse(blank2_path, serial="BLANK-TWO-2")
        prompts2: list[str] = []

        def _ok_child_blank2(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [blank2_disk], _allow_sparse_file_for_tests=True
            )

        writer.write_station(
            batch_file,
            station_name="Bench Two",
            device=blank2_path,
            facts_reader=lambda: [blank2_disk],
            confirm_fn=lambda p: (prompts2.append(p), "y")[1],
            child_runner=_ok_child_blank2,
            **common,
        )
        assert "REAL-HALF-1" in prompts2[0]
        assert "OLD-STATION-SSD" not in prompts2[0]

        st_path.unlink(missing_ok=True)
        blank_path.unlink(missing_ok=True)
        half_path.unlink(missing_ok=True)
        blank2_path.unlink(missing_ok=True)

    def test_p1_new_disk_mode_sees_desktop_automount_that_finished_during_settle(
        self, tmp_path: Path
    ) -> None:
        """Review 4 M1 (Probe P1): desktop mount appearing during settle is unmounted by child."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Auto Mount Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "automount.raw")
        mounted_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=("/run/media/op/SDCARD",),
            is_swap=False,
        )
        unmounted_child = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=(),
            is_swap=False,
        )
        first_sighting = _disk_info_for_sparse(disk_path)
        mounted = _disk_info_for_sparse(disk_path, children=(mounted_child,))
        unmounted = _disk_info_for_sparse(disk_path, children=(unmounted_child,))
        state = {"reads": 0, "unmounted": False}

        def _facts() -> list[Any]:
            state["reads"] += 1
            if state["reads"] == 1:
                return []
            if state["reads"] == 2:
                return [first_sighting]
            return [unmounted] if state["unmounted"] else [mounted]

        def _fake_umount(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            state["unmounted"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                unmount_runner=_fake_umount,
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch_file,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            settle_s=0.05,
            poll_interval_s=0.01,
            _allow_sparse_file_for_tests=True,
        )
        assert res.station_name == "Auto Mount Box"
        assert state["unmounted"] is True
        disk_path.unlink(missing_ok=True)

    def test_r4_root_inspect_runs_before_prompt_fleet_and_ledger_and_cli_inspect_refuses_sparse(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """chief_2 #1: root --inspect runs first, shows contents, refuses station before prompt."""
        import stat

        from _provision import disks, ledger, writer, writer_child

        from tests.unit.test_provision_disks import _create_station_gpt_disk

        if os.geteuid() == 0:
            pytest.skip("requires unprivileged user")

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Inspect Station", "Inspect Blank")
        )

        # 1. writer_child.py --inspect CLI refuses sparse files with structured node_type JSON.
        sparse_cli = _make_sparse_disk(tmp_path / "inspect_cli.raw")
        proc = subprocess.run(
            [
                sys.executable,
                str(PROVISION_DIR / "_provision" / "writer_child.py"),
                "--inspect",
                str(sparse_cli),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        refusal_doc = json.loads(proc.stdout.strip())
        assert refusal_doc["refusal_rule"] == disks.RULE_NODE_TYPE
        sparse_cli.unlink(missing_ok=True)

        # 2. Existing station disk (chmod 0 for operator): root --inspect reads it BEFORE prompt,
        #    so operator is NEVER asked, nothing registered on fleet, nothing in ledger!
        st_path = _create_station_gpt_disk(
            tmp_path / "inspect_st.raw",
            station_id=str(uuid.uuid4()),
            recording_file=("silvasonic/recorder/mic0/data/raw/seg.flac", b"fLaC"),
        )
        before_st = _sparse_disk_fingerprint(st_path)
        st_disk = _disk_info_for_sparse(st_path, serial="INSP-ST-1")
        st_path.chmod(0)
        asked_st: list[str] = []

        def _root_inspector_st(dev: Path, **_kw: Any) -> Any:
            st_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            try:
                return writer_child.inspect_target_disk(
                    dev, facts_reader=lambda: [st_disk], _allow_sparse_file_for_tests=True
                )
            finally:
                st_path.chmod(0)

        try:
            with pytest.raises(disks.DiskRefusalError) as exc_st:
                writer.write_station(
                    batch_file,
                    station_name="Inspect Station",
                    device=st_path,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    fleet_admin_url="https://fleet-admin.example.invalid",
                    fleet_transport=_asgi_transport(real_fleet_client),
                    facts_reader=lambda: [st_disk],
                    inspector_runner=_root_inspector_st,
                    confirm_fn=lambda p: (asked_st.append(p), "y")[1],
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_st.value.rule == disks.RULE_STATION_DATA
            assert asked_st == []
            lp = ledger.ledger_path_for_batch(batch_file)
            assert not lp.exists() or ledger.read_ledger(lp) == []
            assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
            assert (
                real_fleet_client.get("/api/v1/stations?lifecycle=prepared").json()["items"] == []
            )
        finally:
            st_path.chmod(0o600)
            assert _sparse_disk_fingerprint(st_path) == before_st
            st_path.unlink(missing_ok=True)

        # 3. Blank disk (chmod 0 for operator): root --inspect sees blank, shows Contents: blank
        #    (NO "cannot inspect as operator" note!), writes cleanly.
        blank_path = _make_sparse_disk(tmp_path / "inspect_blank.raw")
        blank_disk = _disk_info_for_sparse(blank_path, serial="INSP-BL-2")
        blank_path.chmod(0)
        prompts_blank: list[str] = []

        def _root_inspector_blank(dev: Path, **_kw: Any) -> Any:
            blank_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            try:
                return writer_child.inspect_target_disk(
                    dev, facts_reader=lambda: [blank_disk], _allow_sparse_file_for_tests=True
                )
            finally:
                blank_path.chmod(0)

        def _root_writer_blank(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            blank_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [blank_disk], _allow_sparse_file_for_tests=True
            )

        try:
            res_bl = writer.write_station(
                batch_file,
                station_name="Inspect Blank",
                device=blank_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(real_fleet_client),
                facts_reader=lambda: [blank_disk],
                inspector_runner=_root_inspector_blank,
                confirm_fn=lambda p: (prompts_blank.append(p), "y")[1],
                child_runner=_root_writer_blank,
                _allow_sparse_file_for_tests=True,
            )
            assert res_bl.station_name == "Inspect Blank"
            assert len(prompts_blank) == 1
            assert "Contents:" in prompts_blank[0]
            assert "blank" in prompts_blank[0].lower()
            assert "cannot inspect" not in prompts_blank[0].lower()
        finally:
            blank_path.chmod(0o600)
            blank_path.unlink(missing_ok=True)

    def test_p5_refused_attempt_is_told_apart_from_an_interrupted_one_in_the_same_second(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 M2 (Probe P5): attempt_id separates same-second attempts; legacy ts fallback."""
        from _provision import ledger

        monkeypatch.setattr(ledger, "utc_now_iso", lambda now=None: "2027-01-01T00:00:00Z")
        self.test_r3_m1_retry_after_refused_station_disk_does_not_warn_to_wipe_it(tmp_path)

        # Verify every newly written `started` line carries a valid UUID attempt_id.
        lp = next(tmp_path.glob("*.ledger.jsonl"))
        events = ledger.read_ledger(lp)
        started_events = [e for e in events if e.event == "started"]
        assert started_events
        for ev in started_events:
            assert ev.attempt_id is not None
            uuid.UUID(ev.attempt_id)

        # Legacy compatibility: a `started` line written by an earlier build without attempt_id
        # is still recognized as refused via refused_started_timestamps.
        legacy_dir = tmp_path / "legacy_ts"
        legacy_dir.mkdir()
        legacy_lp = legacy_dir / "legacy.ledger.jsonl"
        legacy_sid = ledger.generate_uuid7()
        legacy_line = {
            "schema_version": ledger.LEDGER_SCHEMA_VERSION,
            "event": "started",
            "batch_id": "legacy-batch",
            "station_id": legacy_sid,
            "name": "Legacy One",
            "host": "silvasonic-legacy-one",
            "bundle_release": "0.14.0+12345678",
            "bundle_sha256": "0" * 64,
            "medium": {"model": "SD", "size_bytes": 64 * 10**9, "serial": "LEGACY-SER-1"},
            "timestamp": "2026-12-01T12:00:00Z",
        }
        legacy_lp.write_text(json.dumps(legacy_line) + "\n", encoding="utf-8")
        claims_path = ledger._claims_path_for_ledger(legacy_lp)
        claims_path.write_text(
            json.dumps(
                {
                    "Legacy One": {
                        "pid": 999999,
                        "starttime": None,
                        "station_id": legacy_sid,
                        "refused_started_timestamps": ["2026-12-01T12:00:00Z"],
                    }
                }
            ),
            encoding="utf-8",
        )
        res = ledger.reserve_station_for_write(
            legacy_lp,
            batch_id="legacy-batch",
            candidates=[("Legacy One", "silvasonic-legacy-one")],
            station_name="Legacy One",
        )
        assert res is not None
        assert res.station_id == legacy_sid
        assert res.prior_medium_serial is None

    def test_p3_busy_disk_of_another_station_is_not_named_as_medium_to_wipe(
        self, tmp_path: Path
    ) -> None:
        """Review 4 L3 (Probe P3): busy before first write is a refusal, not a prior medium."""
        import fcntl

        from _provision import disks, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Second Box",), with_fleet=False
        )
        card1 = _make_sparse_disk(tmp_path / "card1.raw")
        card2 = _make_sparse_disk(tmp_path / "card2.raw")
        d1 = _disk_info_for_sparse(card1, serial="CARD-OF-OTHER-STATION")
        d2 = _disk_info_for_sparse(card2, serial="CARD-TWO")

        def _child_for(disk: Any) -> Any:
            def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
                )

            return _child

        other_writer_fd = os.open(str(card1), os.O_RDONLY)
        fcntl.flock(other_writer_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(disks.DiskRefusalError, match="busy") as exc_busy:
                writer.write_station(
                    batch_file,
                    device=card1,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    secret_command=[str(secret_helper)],
                    facts_reader=lambda: [d1],
                    confirm_fn=lambda _p: "y",
                    child_runner=_child_for(d1),
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_busy.value.rule == disks.RULE_BUSY
        finally:
            fcntl.flock(other_writer_fd, fcntl.LOCK_UN)
            os.close(other_writer_fd)

        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        assert [e.event for e in events] == ["started"]
        messages: list[str] = []
        prompts: list[str] = []
        writer.write_station(
            batch_file,
            device=card2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=lambda: [d2],
            confirm_fn=lambda p: (prompts.append(p), "y")[1],
            child_runner=_child_for(d2),
            progress_fn=messages.append,
            _allow_sparse_file_for_tests=True,
        )
        assert not any("CARD-OF-OTHER-STATION" in m for m in messages), messages
        assert not any("CARD-OF-OTHER-STATION" in p for p in prompts), prompts
        card1.unlink(missing_ok=True)
        card2.unlink(missing_ok=True)

    def test_l2_step1_clear_table_zeros_sector0_primary_and_backup_gpt(
        self, tmp_path: Path
    ) -> None:
        """Review 4 L2 (C24): step 1 clears sector 0, primary GPT, AND backup GPT areas."""
        from _provision import writer, writer_child
        from silvasonic_layout import table

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Clear Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "clear_check.raw")
        disk = _disk_info_for_sparse(disk_path, serial="CLR-SER-1")

        layout = table.compute_layout(disk.size_bytes)
        ss = layout.sector_size
        ent_sectors = table.entry_array_sectors(ss)
        backup_header_lba = layout.total_sectors - 1
        backup_entries_lba = backup_header_lba - ent_sectors

        regions: list[tuple[str, int, int]] = [
            ("sector0", 0, ss),
            ("primary_header", 1 * ss, ss),
            ("primary_entries", 2 * ss, ent_sectors * ss),
            ("backup_entries", backup_entries_lba * ss, ent_sectors * ss),
            ("backup_header", backup_header_lba * ss, ss),
        ]
        # Pre-fill every GPT region with non-zero bytes (not a valid Silvasonic 6-label table).
        fd = os.open(str(disk_path), os.O_RDWR)
        try:
            for _name, off, length in regions:
                os.pwrite(fd, b"\xab" * length, off)
            os.fsync(fd)
        finally:
            os.close(fd)

        class _StopAfterClear(BaseException):
            pass

        checked_at_clear: dict[str, bool] = {}

        def _hook(step: str) -> None:
            if step == "after_clear_table":
                with disk_path.open("rb") as fh:
                    for name, off, length in regions:
                        fh.seek(off)
                        checked_at_clear[name] = fh.read(length) == b"\x00" * length
                raise _StopAfterClear("checked step 1")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk],
                _allow_sparse_file_for_tests=True,
                _step_hook=_hook,
            )

        with pytest.raises(_StopAfterClear):
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )

        assert set(checked_at_clear) == {name for name, _, _ in regions}
        for name, is_zeroed in checked_at_clear.items():
            assert is_zeroed, f"step 1 did not zero {name}"
        disk_path.unlink(missing_ok=True)

    def test_l4_discover_refuses_multiple_new_disks_and_rpiboot_filters_by_device(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 L4 (W04b, W18): >1 new disk refuses; --rpiboot --device picks named disk."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("Dual Target",), with_fleet=False
        )
        d1_path = _make_sparse_disk(tmp_path / "aaa_card.raw")
        d2_path = _make_sparse_disk(tmp_path / "zzz_nvme.raw")
        d1 = _disk_info_for_sparse(d1_path, name="sdb", serial="SER-DISK-1")
        d2 = _disk_info_for_sparse(d2_path, name="sdc", serial="SER-DISK-2")
        before_d1 = _sparse_disk_fingerprint(d1_path)
        before_d2 = _sparse_disk_fingerprint(d2_path)

        # W04b: two new disks appear without --device -> refused, neither disk touched.
        polls = {"n": 0}

        def _two_appear_facts() -> list[disks.DiskInfo]:
            polls["n"] += 1
            return [] if polls["n"] == 1 else [d1, d2]

        with pytest.raises(disks.DiskError, match="more than one new disk"):
            writer.write_station(
                batch_file,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_two_appear_facts,
                confirm_fn=lambda _p: "y",
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        assert _sparse_disk_fingerprint(d1_path) == before_d1
        assert _sparse_disk_fingerprint(d2_path) == before_d2

        # W18: --rpiboot + --device <d2> when [d1 (other port), d2 (board port)] appear
        # -> writes d2, leaves d1 untouched.
        import shutil

        d1_other_port = _disk_info_for_sparse(
            d1_path, name="sdb", serial="SER-DISK-1", usb_port="1-9"
        )
        d2_board_port = _disk_info_for_sparse(
            d2_path, name="sdc", serial="SER-DISK-2", usb_port="1-2.1"
        )
        usb_root = tmp_path / "sys_usb"
        board_dir = usb_root / "1-2.1"
        board_dir.mkdir(parents=True)
        (board_dir / "idVendor").write_text("0a5c\n", encoding="ascii")
        (board_dir / "idProduct").write_text("2712\n", encoding="ascii")
        (board_dir / "serial").write_text("10000000abcde002\n", encoding="ascii")

        gadget_dir = tmp_path / "mass-storage-gadget64"
        gadget_dir.mkdir()
        (gadget_dir / "boot.img").write_bytes(b"img")

        # Keep real shutil.which for non-rpiboot tools (debugfs, mkfs.vfat, mke2fs, etc.).
        real_which = shutil.which
        monkeypatch.setattr(
            writer.shutil,
            "which",
            lambda cmd: "/usr/bin/rpiboot" if cmd == "rpiboot" else real_which(cmd),
        )

        rpiboot_polls = {"n": 0}

        def _rpiboot_facts() -> list[disks.DiskInfo]:
            rpiboot_polls["n"] += 1
            return [] if rpiboot_polls["n"] == 1 else [d1_other_port, d2_board_port]

        def _fake_rpiboot(cmd: Any, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(list(cmd), 0, b"ok", b"")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1_other_port, d2_board_port],
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch_file,
            device=d2_path,
            rpiboot=True,
            bootloader_mode="never",
            gadget_dir=gadget_dir,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_rpiboot_facts,
            rpiboot_runner=_fake_rpiboot,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            _allow_sparse_file_for_tests=True,
        )
        assert res.device_path == str(d2_path)
        assert _sparse_disk_fingerprint(d1_path) == before_d1
        assert _sparse_disk_fingerprint(d2_path) != before_d2
        d1_path.unlink(missing_ok=True)
        d2_path.unlink(missing_ok=True)

    @pytest.mark.parametrize("bad_answer", ["59.6", "128.0 Twin Reader", "59.6 Wrong Reader"])
    def test_l4_size_model_override_rejects_partial_or_wrong_answers_end_to_end(
        self, tmp_path: Path, bad_answer: str
    ) -> None:
        """Review 4 L4 (W12, D05b, D06b): empty-serial override refuses wrong size/model/1-token."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch_and_cache(
            tmp_path, station_names=("NoSer Box",), with_fleet=False
        )
        disk_path = _make_sparse_disk(tmp_path / "noser.raw")
        before_fp = _sparse_disk_fingerprint(disk_path)
        disk = _disk_info_for_sparse(disk_path, model="Twin Reader", serial="")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [disk], _allow_sparse_file_for_tests=True
            )

        with pytest.raises(disks.DiskRefusalError) as exc_bad:
            writer.write_station(
                batch_file,
                device=disk_path,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=lambda: [disk],
                confirm_fn=lambda _p: bad_answer,
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
        assert exc_bad.value.rule == disks.RULE_SERIAL
        assert _sparse_disk_fingerprint(disk_path) == before_fp
        disk_path.unlink(missing_ok=True)

    def test_l4_cli_write_forwards_all_options_to_write_station(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 L4 (X01-X04): provision.py write forwards every CLI option to write_station."""
        import provision
        from _provision import writer

        captured: dict[str, Any] = {}
        fake_result = writer.ProvisionedMediumResult(
            batch_id="spring-2027",
            station_id="01950000-0000-7000-8000-000000abcdef",
            station_name="Alpha",
            host="silvasonic-alpha",
            device_path="/dev/sdb",
            gpt_guid="11111111-2222-4333-8444-555555555555",
            bundle_release="0.14.0+12345678",
            token_id=None,
            token_prefix=None,
            token_status="pending",
            ssh_host_key_fingerprints={"ed25519": "SHA256:fakefp"},
            total_bytes=4096,
            total_seconds=1.0,
        )

        def _spy_write(batch_path: Path, **kwargs: Any) -> writer.ProvisionedMediumResult:
            captured["batch_path"] = batch_path
            captured.update(kwargs)
            return fake_result

        monkeypatch.setattr(writer, "write_station", _spy_write)

        batch_arg = tmp_path / "batch.toml"
        gadget_arg = tmp_path / "gadget"
        cache_arg = tmp_path / "cache"
        models_arg = tmp_path / "models"
        keyring_arg = tmp_path / "keyring.pem"

        rc = provision.main(
            [
                "write",
                str(batch_arg),
                "--station",
                "Alpha",
                "--device",
                "/dev/sdb",
                "--wipe",
                "--rpiboot",
                "--gadget-dir",
                str(gadget_arg),
                "--rpiboot-timeout",
                "45",
                "--fleet-admin-url",
                "https://admin.example.invalid",
                "--secret-cmd",
                "/usr/local/bin/sec",
                "--cache-dir",
                str(cache_arg),
                "--model-cache",
                str(models_arg),
                "--keyring",
                str(keyring_arg),
            ]
        )
        assert rc == 0
        assert captured["batch_path"] == batch_arg
        assert captured["station_name"] == "Alpha"
        assert captured["device"] == Path("/dev/sdb")
        assert captured["wipe"] is True
        assert captured["rpiboot"] is True
        assert captured["gadget_dir"] == gadget_arg
        assert captured["rpiboot_timeout_s"] == 45
        assert captured["fleet_admin_url"] == "https://admin.example.invalid"
        assert captured["secret_command"] == "/usr/local/bin/sec"
        assert captured["cache_dir"] == cache_arg
        assert captured["model_cache"] == models_arg
        assert captured["keyring_path"] == keyring_arg

    def test_r8_sudo_inspector_has_no_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """R8 (L5): typing the sudo password for --inspect must have no time limit."""
        from _provision import disks, writer, writer_child

        fake_disk = disks.DiskInfo(
            name="sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=64 * 1000**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="USB Reader",
            serial="SER-R8",
        )
        fake_inspection = writer_child.DiskInspection(
            disk=fake_disk,
            all_disks=(fake_disk,),
            station_probe=disks.ExistingStationProbe(has_six_labels=False),
            contents_summary="blank",
        )
        payload = json.dumps(fake_inspection.to_dict()).encode("utf-8")

        seen_runner_timeouts: list[object] = []

        def _fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            assert cmd[0] == "sudo"
            assert "--inspect" in cmd
            seen_runner_timeouts.append(kwargs.get("timeout", "MISSING"))
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        res = writer.run_sudo_inspector(Path("/dev/sdb"), runner=_fake_runner)
        assert res.disk.serial == "SER-R8"
        assert seen_runner_timeouts == [None]

        seen_clean_timeouts: list[object] = []

        def _fake_clean_subproc(
            cmd: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[bytes]:
            assert cmd[0] == "sudo"
            assert "--inspect" in cmd
            seen_clean_timeouts.append(kwargs.get("timeout", "MISSING"))
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        monkeypatch.setattr(writer, "run_clean_subprocess", _fake_clean_subproc)
        res2 = writer.run_sudo_inspector(Path("/dev/sdb"))
        assert res2.disk.serial == "SER-R8"
        assert seen_clean_timeouts == [None]

    def test_r9_child_script_does_not_shadow_stdlib_secrets(self) -> None:
        """R9 (L6): writer_child drops its own dir from sys.path so import secrets gets stdlib."""
        child = PROVISION_DIR / "_provision" / "writer_child.py"
        code = (
            f"import pathlib, runpy, sys\n"
            f"script_dir = str(pathlib.Path({str(child)!r}).resolve().parent)\n"
            f"sys.path[0] = script_dir\n"
            f"runpy.run_path({str(child)!r}, run_name='x')\n"
            f"assert all(pathlib.Path(p or '.').resolve() != pathlib.Path(script_dir) "
            f"for p in sys.path), sys.path\n"
            f"import secrets\n"
            f"assert pathlib.Path(secrets.__file__).resolve().parent != pathlib.Path(script_dir)\n"
            f"tok = secrets.token_hex(4)\n"
            f"assert len(tok) == 8\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"

    def test_r3_ctrl_c_during_put_keeps_station_id(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R3 (M3): Ctrl-C after PUT reaches the server keeps station_id so next run succeeds."""
        from _provision import ledger, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Ctrl C",))
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        real = _asgi_transport(real_fleet_client)
        state = {"n": 0}
        put_urls: list[str] = []

        def _tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            res = real(m, u, h, b, t)
            if m == "PUT":
                put_urls.append(u)
                if state["n"] == 0:
                    state["n"] = 1
                    raise KeyboardInterrupt
            return res

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        kw: dict[str, Any] = dict(
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_tr,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(KeyboardInterrupt):
            writer.write_station(batch, **kw)

        lp = ledger.ledger_path_for_batch(batch)
        claims = json.loads(ledger._claims_path_for_ledger(lp).read_text(encoding="utf-8"))
        assert "Ctrl C" in claims
        first_sid = claims["Ctrl C"]["station_id"]

        res = writer.write_station(batch, **kw)
        assert res.token_status == "minted"
        assert res.station_id == first_sid
        assert len(put_urls) == 2
        assert put_urls[0] == put_urls[1]
        p.unlink(missing_ok=True)

    def test_r3_server_5xx_after_commit_keeps_station_id(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R3 (M3): 5xx after PUT commits keeps station_id so next run completes."""
        from _provision import fleet_client, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Bad Gateway",))
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        real = _asgi_transport(real_fleet_client)
        state = {"n": 0}
        put_urls: list[str] = []

        def _tr(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            res = real(m, u, h, b, t)
            if m == "PUT":
                put_urls.append(u)
                if state["n"] == 0:
                    state["n"] = 1
                    return 502, {}, b"<html>bad gateway</html>"
            return res

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        kw: dict[str, Any] = dict(
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_tr,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(fleet_client.FleetError):
            writer.write_station(batch, **kw)

        res = writer.write_station(batch, **kw)
        assert res.token_status == "minted"
        assert len(put_urls) == 2
        assert put_urls[0] == put_urls[1]
        p.unlink(missing_ok=True)

    def test_r3_lost_answer_keeps_station_id_and_409_releases_reservation(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R3 (M3): lost PUT answer keeps station_id; 409 conflict releases the reservation."""
        from _provision import fleet_client, ledger, writer, writer_child

        # Part 1: lost answer after server committed PUT, interrupted before `started`.
        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path / "lost", station_names=("Lost",)
        )
        p = _make_sparse_disk(tmp_path / "lost" / "d.raw")
        d = _disk_info_for_sparse(p)
        real = _asgi_transport(real_fleet_client)
        state = {"n": 0}
        put_urls: list[str] = []

        def _tr_lost(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            res = real(m, u, h, b, t)
            if m == "PUT":
                put_urls.append(u)
                if state["n"] == 0:
                    state["n"] = 1
                    raise fleet_client.FleetUnavailableError("connection reset after commit")
            return res

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        def _abort_on_pending(msg: str) -> None:
            if "pending" in msg.lower():
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_tr_lost,
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                progress_fn=_abort_on_pending,
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch,
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_tr_lost,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            _allow_sparse_file_for_tests=True,
        )
        assert res.token_status == "minted"
        assert len(put_urls) == 2
        assert put_urls[0] == put_urls[1]
        assert res.station_id == put_urls[0].rsplit("/", 1)[-1]
        p.unlink(missing_ok=True)

        # Part 2: 409 conflict proves nothing was stored and releases the reservation.
        built2, cache2, batch2, sec2 = _setup_batch_and_cache(
            tmp_path / "conflict", station_names=("Taken Name",)
        )
        p2 = _make_sparse_disk(tmp_path / "conflict" / "d2.raw")
        d2 = _disk_info_for_sparse(p2)
        other_sid = str(uuid.uuid4())
        r_pre = real_fleet_client.put(
            f"/api/v1/stations/{other_sid}",
            json={"name": "Taken Name", "group": "field-north"},
            headers={"X-Silvasonic-Csrf": "1"},
        )
        assert r_pre.status_code == 201
        with pytest.raises(fleet_client.FleetConflictError):
            writer.write_station(
                batch2,
                device=p2,
                keyring_path=built2.keyring_path,
                cache_dir=cache2,
                secret_command=[str(sec2)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=real,
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
        lp2 = ledger.ledger_path_for_batch(batch2)
        claims2_path = ledger._claims_path_for_ledger(lp2)
        claims2 = (
            json.loads(claims2_path.read_text(encoding="utf-8")) if claims2_path.exists() else {}
        )
        assert "Taken Name" not in claims2
        p2.unlink(missing_ok=True)

    def test_r5_unmount_failure_is_refusal_revokes_token_and_not_interrupted(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R5 (L2): failed unmount before first byte refuses, revokes token, not interrupted."""
        from _provision import disks, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Busy Umount",))
        p = _make_sparse_disk(tmp_path / "a.raw")
        m = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=("/run/media/op/CARD",),
            is_swap=False,
        )
        d = _disk_info_for_sparse(p, serial="CARD-A", children=(m,))
        before = _sparse_disk_fingerprint(p)
        real_tr = _asgi_transport(real_fleet_client)

        def _um_fail(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 32, b"", b"target is busy")

        def _child_for(disk_obj: Any, **kw: Any) -> Any:
            def _c(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
                return writer_child.execute_write_plan(
                    writer_child.load_write_plan(plan_path),
                    facts_reader=lambda: [disk_obj],
                    _allow_sparse_file_for_tests=True,
                    **kw,
                )

            return _c

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=real_tr,
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=_child_for(d, unmount_runner=_um_fail),
                **base,
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        res = writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=_child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert res.token_status == "minted"
        assert not any("CARD-A" in msg for msg in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_r5_write_protected_card_is_refusal_revokes_token_and_not_interrupted(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5 (L2): write-protected card (EROFS) is a refusal, revokes token, not interrupted."""
        import errno

        from _provision import disks, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("RO Card",))
        p = _make_sparse_disk(tmp_path / "ro.raw")
        d = _disk_info_for_sparse(p, serial="CARD-RO")
        before = _sparse_disk_fingerprint(p)
        real_tr = _asgi_transport(real_fleet_client)

        orig_open = os.open

        def _erofs_on_rw(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if os.fspath(path) == str(p.resolve()) and (flags & os.O_RDWR):
                raise OSError(errno.EROFS, "Read-only file system")
            return orig_open(path, flags, *args, **kwargs)

        def _child_for(disk_obj: Any) -> Any:
            def _c(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
                return writer_child.execute_write_plan(
                    writer_child.load_write_plan(plan_path),
                    facts_reader=lambda: [disk_obj],
                    _allow_sparse_file_for_tests=True,
                )

            return _c

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=real_tr,
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        monkeypatch.setattr(os, "open", _erofs_on_rw)
        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=_child_for(d),
                **base,
            )
        monkeypatch.setattr(os, "open", orig_open)

        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        p2 = _make_sparse_disk(tmp_path / "rw.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-RW")
        msgs: list[str] = []
        res = writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=_child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert res.token_status == "minted"
        assert not any("CARD-RO" in msg for msg in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_r6_warning_names_every_distinct_interrupted_medium(self, tmp_path: Path) -> None:
        """R6 (L3): after several interrupted media, write warns about every distinct one."""
        from _provision import ledger, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Multi Warn",), with_fleet=False
        )
        lp = ledger.ledger_path_for_batch(batch)
        sid = ledger.generate_uuid7()
        for serial in ("CARD-A", "CARD-B"):
            ledger.record_write_started(
                lp,
                batch_id="bench-2027",
                station_id=sid,
                name="Multi Warn",
                host="silvasonic-multi-warn",
                bundle_release=built.release,
                bundle_sha256=built.bundle_sha256,
                medium=ledger.MediumRecord(serial=serial),
            )
        refused_ev = ledger.record_write_started(
            lp,
            batch_id="bench-2027",
            station_id=sid,
            name="Multi Warn",
            host="silvasonic-multi-warn",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(serial="CARD-REFUSED"),
        )
        ledger.mark_started_refused(
            lp, "Multi Warn", refused_ev.timestamp, attempt_id=refused_ev.attempt_id
        )

        p3 = _make_sparse_disk(tmp_path / "c.raw")
        d3 = _disk_info_for_sparse(p3, serial="CARD-C")
        prompts: list[str] = []
        msgs: list[str] = []

        def _confirm(text: str) -> str:
            prompts.append(text)
            return "y"

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d3],
                _allow_sparse_file_for_tests=True,
            )

        writer.write_station(
            batch,
            device=p3,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            facts_reader=lambda: [d3],
            confirm_fn=_confirm,
            child_runner=_child,
            progress_fn=msgs.append,
            _allow_sparse_file_for_tests=True,
        )
        assert any("CARD-A" in m and "CARD-B" in m for m in msgs), msgs
        assert "CARD-A" in prompts[0] and "CARD-B" in prompts[0], prompts[0]
        assert "CARD-REFUSED" not in prompts[0]
        assert not any("CARD-REFUSED" in m for m in msgs)
        p3.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        ("case", "expected_phrase"),
        [
            ("certificate_refused", "certificate"),
            ("unreachable", "unreachable"),
            ("unsupported", "no station registration"),
        ],
    )
    def test_r7_token_pending_names_redacted_cause(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        expected_phrase: str,
    ) -> None:
        """R7 (L4): token: pending explains why (cert/unreachable/no registration), redacted."""
        import http.client
        import ssl

        from _provision import ledger, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Pending",))
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        msgs: list[str] = []
        transport: Any = None

        if case == "certificate_refused":

            def _cert_boom(self: Any, *_a: Any, **_kw: Any) -> None:
                raise ssl.SSLCertVerificationError(f"certificate expired ({CANARY_WIFI_PSK})")

            monkeypatch.setattr(http.client.HTTPSConnection, "request", _cert_boom)
        elif case == "unreachable":

            def _net_boom(self: Any, *_a: Any, **_kw: Any) -> None:
                raise ConnectionRefusedError(f"dial failed ({CANARY_WIFI_PSK})")

            monkeypatch.setattr(http.client.HTTPSConnection, "request", _net_boom)
        else:

            def _old_tr(*_a: Any) -> tuple[int, Mapping[str, str], bytes]:
                return 404, {}, b'{"detail":"not found"}'

            transport = _old_tr

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        res = writer.write_station(
            batch,
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=transport,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            progress_fn=msgs.append,
            _allow_sparse_file_for_tests=True,
        )
        assert res.token_status == "pending"
        assert res.token_may_exist_on_server is False
        assert any(expected_phrase in m.lower() for m in msgs), msgs
        joined = "\n".join(msgs)
        assert CANARY_WIFI_PSK not in joined
        if case in {"certificate_refused", "unreachable"}:
            assert "[REDACTED]" in joined
        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch))
        assert events[-1].token_status == "pending"
        assert events[-1].token_may_exist_on_server is False
        p.unlink(missing_ok=True)

    def test_r7_lost_post_response_marks_possible_server_token_and_next_run_revokes_it(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R7 (L4): lost POST answer notes possible server token in msg+ledger; next run revokes."""
        from _provision import fleet_client, ledger, writer, writer_child

        real_tr = _asgi_transport(real_fleet_client)

        # Part 1: completed write after lost POST response -> message & ledger say token may exist.
        built1, cache1, batch1, sec1 = _setup_batch_and_cache(
            tmp_path / "p1", station_names=("Lost Post Done",)
        )
        p1 = _make_sparse_disk(tmp_path / "p1" / "d.raw")
        d1 = _disk_info_for_sparse(p1)
        msgs1: list[str] = []

        def _tr_lose_post(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            res = real_tr(m, u, h, b, t)
            if m == "POST":
                raise fleet_client.FleetUnavailableError("response timeout after POST")
            return res

        def _child_for(disk_obj: Any, **kw: Any) -> Any:
            def _c(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
                return writer_child.execute_write_plan(
                    writer_child.load_write_plan(plan_path),
                    facts_reader=lambda: [disk_obj],
                    _allow_sparse_file_for_tests=True,
                    **kw,
                )

            return _c

        r1 = writer.write_station(
            batch1,
            device=p1,
            keyring_path=built1.keyring_path,
            cache_dir=cache1,
            secret_command=[str(sec1)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_tr_lose_post,
            facts_reader=lambda: [d1],
            confirm_fn=lambda _p: "y",
            child_runner=_child_for(d1),
            progress_fn=msgs1.append,
            _allow_sparse_file_for_tests=True,
        )
        assert r1.token_status == "pending"
        assert r1.token_may_exist_on_server is True
        assert any("token may exist on the server" in m.lower() for m in msgs1), msgs1
        ev1 = ledger.read_ledger(ledger.ledger_path_for_batch(batch1))
        assert [e.event for e in ev1] == ["started", "written"]
        assert all(e.token_may_exist_on_server is True for e in ev1)
        p1.unlink(missing_ok=True)

        # Part 2: lost POST response + interrupted write -> next run revokes the stray token.
        built2, cache2, batch2, sec2 = _setup_batch_and_cache(
            tmp_path / "p2", station_names=("Lost Post Retry",)
        )
        p2 = _make_sparse_disk(tmp_path / "p2" / "d.raw")
        d2 = _disk_info_for_sparse(p2)
        msgs2: list[str] = []

        def _kill_before_clear(point: str) -> None:
            if point == "before_clear_table":
                raise RuntimeError("simulated crash after lost POST")

        with pytest.raises(RuntimeError, match="simulated crash"):
            writer.write_station(
                batch2,
                device=p2,
                keyring_path=built2.keyring_path,
                cache_dir=cache2,
                secret_command=[str(sec2)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_tr_lose_post,
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: "y",
                child_runner=_child_for(d2, _step_hook=_kill_before_clear),
                progress_fn=msgs2.append,
                _allow_sparse_file_for_tests=True,
            )
        ev2_before = ledger.read_ledger(ledger.ledger_path_for_batch(batch2))
        assert ev2_before[-1].event == "started"
        assert ev2_before[-1].token_may_exist_on_server is True
        sid2 = ev2_before[-1].station_id

        items_before = [
            it
            for it in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
            if it["station_id"] == sid2
        ]
        assert len(items_before) == 1
        stray_token_id = items_before[0]["id"]

        r2 = writer.write_station(
            batch2,
            device=p2,
            keyring_path=built2.keyring_path,
            cache_dir=cache2,
            secret_command=[str(sec2)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=real_tr,
            facts_reader=lambda: [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_child_for(d2),
            _allow_sparse_file_for_tests=True,
        )
        assert r2.station_id == sid2
        assert r2.token_status == "minted"
        assert r2.token_may_exist_on_server is False
        items_after = [
            it
            for it in real_fleet_client.get("/api/v1/station-tokens").json()["items"]
            if it["station_id"] == sid2
        ]
        assert len(items_after) == 1
        assert items_after[0]["id"] == r2.token_id
        assert items_after[0]["id"] != stray_token_id
        p2.unlink(missing_ok=True)

    def test_r4_every_readback_flushes_and_drops_page_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R4 (L1): fsync + POSIX_FADV_DONTNEED run over every partition and both GPT areas."""
        from _provision import writer, writer_child
        from silvasonic_layout import table

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Cache Drop",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)

        events: list[tuple[Any, ...]] = []
        orig_fsync = os.fsync
        orig_fadvise = os.posix_fadvise
        orig_run_tool = writer_child._run_tool
        orig_parse_gpt = table.parse_gpt

        def _spy_fsync(fd: int) -> None:
            events.append(("fsync", fd))
            orig_fsync(fd)

        def _spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
            events.append(("fadvise", fd, offset, length, advice))
            orig_fadvise(fd, offset, length, advice)

        def _spy_run_tool(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            tool = Path(cmd[0]).name if cmd else ""
            if tool == "mtype":
                events.append(("readback_bootsel",))
            elif tool == "e2fsck":
                events.append(("readback_data_fsck",))
            elif (
                tool == "debugfs"
                and "-R" in cmd
                and "cat" in str(cmd)
                and "/etc/machine-id" in str(cmd)
            ):
                events.append(("readback_machine_id", str(cmd[-1])))
            return orig_run_tool(cmd, **kwargs)

        def _spy_parse_gpt(target: Path, **kwargs: Any) -> Any:
            events.append(("readback_gpt", str(target)))
            return orig_parse_gpt(target, **kwargs)

        monkeypatch.setattr(os, "fsync", _spy_fsync)
        monkeypatch.setattr(os, "posix_fadvise", _spy_fadvise)
        monkeypatch.setattr(writer_child, "_run_tool", _spy_run_tool)
        monkeypatch.setattr(table, "parse_gpt", _spy_parse_gpt)

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        writer.write_station(
            batch,
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            _allow_sparse_file_for_tests=True,
        )

        # Collect every (index, offset, length) fadvise that was immediately preceded by fsync
        # on the same fd and used POSIX_FADV_DONTNEED.
        drops: list[tuple[int, int, int]] = []
        for idx, ev in enumerate(events):
            if ev[0] == "fadvise":
                _, fd, off, length, advice = ev
                assert advice == os.POSIX_FADV_DONTNEED
                assert idx > 0 and events[idx - 1] == ("fsync", fd), (
                    f"fadvise at ({off}, {length}) was not preceded by os.fsync"
                )
                drops.append((idx, off, length))

        parsed = orig_parse_gpt(p)
        by_label = {part.label: part for part in parsed.partitions}

        # 1. bootsel drop must happen BEFORE mtype read-back.
        bootsel = by_label["bootsel"]
        b_off = bootsel.start_lba * 512
        b_size = bootsel.size_sectors * 512
        mtype_idx = next(i for i, e in enumerate(events) if e[0] == "readback_bootsel")
        assert any(
            i < mtype_idx and off == b_off and length >= b_size for i, off, length in drops
        ), "missing fsync+DONTNEED drop for bootsel before mtype"

        # 2. All 4 slot partitions dropped for step 3 AND again after data creation.
        for label in ("boot-a", "boot-b"):
            part = by_label[label]
            p_off = part.start_lba * 512
            matching = [d_ev for d_ev in drops if d_ev[1] == p_off and d_ev[2] > 0]
            assert len(matching) >= 2, f"expected >=2 drops for {label}, got {matching}"

        # 3. root-a and root-b: step 3 image read-back + step 4 machine-id read-back (before
        #    debugfs cat /etc/machine-id) + step 4 post-mid hash + step 5 re-hash.
        mid_indices = [i for i, e in enumerate(events) if e[0] == "readback_machine_id"]
        assert len(mid_indices) == 2
        for root_label, mid_idx in zip(("root-a", "root-b"), mid_indices, strict=True):
            part = by_label[root_label]
            r_off = part.start_lba * 512
            r_size = part.size_sectors * 512
            assert any(
                i < mid_idx and off == r_off and length >= r_size for i, off, length in drops
            ), f"missing full-partition fsync+DONTNEED drop for {root_label} before machine-id cat"
            matching = [d_ev for d_ev in drops if d_ev[1] == r_off and d_ev[2] > 0]
            assert len(matching) >= 4, f"expected >=4 drops for {root_label}, got {matching}"

        # 4. data partition dropped BEFORE e2fsck -fn / debugfs read-back.
        data_p = by_label["data"]
        d_off = data_p.start_lba * 512
        d_size = data_p.size_sectors * 512
        fsck_idx = next(i for i, e in enumerate(events) if e[0] == "readback_data_fsck")
        assert any(
            i < fsck_idx and off == d_off and length >= d_size for i, off, length in drops
        ), "missing fsync+DONTNEED drop for data before e2fsck/debugfs read-back"

        # 5. Both GPT table areas (primary at LBA 0 and backup at end of disk) dropped BEFORE
        #    table.parse_gpt read-back.
        ent_sectors = table.entry_array_sectors(512)
        primary_size = (2 + ent_sectors) * 512
        total_sectors = p.stat().st_size // 512
        backup_off = ((total_sectors - 1) - ent_sectors) * 512
        backup_size = (ent_sectors + 1) * 512
        gpt_idx = max(i for i, e in enumerate(events) if e[0] == "readback_gpt")
        assert any(
            i < gpt_idx and off == 0 and length >= primary_size for i, off, length in drops
        ), "missing fsync+DONTNEED drop for primary GPT area before parse_gpt"
        assert any(
            i < gpt_idx and off == backup_off and length >= backup_size for i, off, length in drops
        ), "missing fsync+DONTNEED drop for backup GPT area before parse_gpt"
        p.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        "corrupt_path",
        ["/host/ssh/ssh_host_ed25519_key", "/host/ssh/authorized_keys/station"],
    )
    def test_r4_ssh_host_keys_and_authorized_keys_in_content_readback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_path: str
    ) -> None:
        """R4 (L1): SSH host keys and authorized_keys are in readback_files and mismatch fails."""
        from _provision import writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("SSH Readback",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        seen_plans: list[writer_child.WritePlan] = []
        orig_cat = writer_child._debugfs_cat_bytes

        def _corrupt_cat(ext4_target: str, inner_path: str, **kwargs: Any) -> bytes:
            data = orig_cat(ext4_target, inner_path, **kwargs)
            if inner_path == corrupt_path:
                return data + b"CORRUPTED"
            return data

        monkeypatch.setattr(writer_child, "_debugfs_cat_bytes", _corrupt_cat)

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            seen_plans.append(plan)
            return writer_child.execute_write_plan(
                plan, facts_reader=lambda: [d], _allow_sparse_file_for_tests=True
            )

        with pytest.raises(writer_child.ReadbackError, match=corrupt_path.lstrip("/")):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=lambda: [d],
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
        assert len(seen_plans) == 1
        rb = set(seen_plans[0].readback_files)
        for expected_rel in (
            "host/ssh/ssh_host_ed25519_key",
            "host/ssh/ssh_host_ed25519_key.pub",
            "host/ssh/ssh_host_ecdsa_key",
            "host/ssh/ssh_host_ecdsa_key.pub",
            "host/ssh/ssh_host_rsa_key",
            "host/ssh/ssh_host_rsa_key.pub",
            "host/ssh/authorized_keys/station",
        ):
            assert expected_rel in rb, f"missing {expected_rel} in readback_files"
        p.unlink(missing_ok=True)

    def test_r1_card_swapped_in_reader_between_prompt_and_child_is_refused(
        self, tmp_path: Path
    ) -> None:
        """R1 (M1): card swapped in same reader (blank -> exFAT) is refused; bytes untouched."""
        from _provision import disks, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Swap",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "d.raw")
        shown = _disk_info_for_sparse(p)
        photo = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=(),
            is_swap=False,
        )
        other = _disk_info_for_sparse(p, children=(photo,))
        state = {"swapped": False}
        prompts: list[str] = []

        def _facts() -> list[Any]:
            return [other if state["swapped"] else shown]

        def _confirm(text: str) -> str:
            prompts.append(text)
            state["swapped"] = True
            with p.open("r+b") as fh:
                fh.seek(200 * 1024**2)
                fh.write(b"HOLIDAY PHOTOS")
            return "y"

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=_facts,
                _allow_sparse_file_for_tests=True,
            )

        with pytest.raises(disks.DiskRefusalError, match="changed since it was shown"):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=_facts,
                confirm_fn=_confirm,
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
        assert "Contents:    blank" in prompts[0]
        with p.open("rb") as fh:
            fh.seek(200 * 1024**2)
            assert fh.read(14) == b"HOLIDAY PHOTOS"
        p.unlink(missing_ok=True)

    @pytest.mark.parametrize(
        ("shown_seq", "child_seq", "expect_refusal"),
        [
            (11, 12, True),
            (None, 12, True),
            (11, None, True),
            (None, None, False),
            (11, 11, False),
        ],
    )
    def test_r1_blank_cards_differing_only_in_diskseq(
        self,
        tmp_path: Path,
        shown_seq: int | None,
        child_seq: int | None,
        expect_refusal: bool,
    ) -> None:
        """R1 (M1): two blank cards differing only in diskseq (or missing on one side) refuse."""
        from dataclasses import replace

        from _provision import disks, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Seq Test",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "d.raw")
        before = _sparse_disk_fingerprint(p)
        base_d = _disk_info_for_sparse(p)
        shown = replace(base_d, diskseq=shown_seq)
        after = replace(base_d, diskseq=child_seq)
        state = {"swapped": False}

        def _facts() -> list[Any]:
            return [after if state["swapped"] else shown]

        def _confirm(_text: str) -> str:
            state["swapped"] = True
            return "y"

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=_facts,
                _allow_sparse_file_for_tests=True,
            )

        if expect_refusal:
            with pytest.raises(disks.DiskRefusalError, match="changed since it was shown"):
                writer.write_station(
                    batch,
                    device=p,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    facts_reader=_facts,
                    confirm_fn=_confirm,
                    child_runner=_child,
                    _allow_sparse_file_for_tests=True,
                )
            assert _sparse_disk_fingerprint(p) == before
        else:
            res = writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=_facts,
                confirm_fn=_confirm,
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
            assert res.station_name == "Seq Test"
        p.unlink(missing_ok=True)

    def test_r1_wipe_confirmed_for_one_station_refuses_another_station_in_same_reader(
        self, tmp_path: Path
    ) -> None:
        """R1 (M1): --wipe confirmed for station A refuses when station B is found in child."""
        from _provision import disks, writer, writer_child

        from tests.unit.test_provision_disks import _create_station_gpt_disk

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Wipe Swap",), with_fleet=False
        )
        sid_a = "0197a000-0000-7000-8000-00000000000a"
        sid_b = "0197a000-0000-7000-8000-00000000000b"
        p = _create_station_gpt_disk(tmp_path / "slot.raw", station_id=sid_a)
        # Pre-create station B image contents to swap into the same file (same reader/inode/serial).
        p_b = _create_station_gpt_disk(
            tmp_path / "station_b.raw",
            station_id=sid_b,
            recording_file=("silvasonic/recorder/mic0/data/raw/clip.flac", b"fLaC-B"),
        )
        d = _disk_info_for_sparse(p, serial="READER-WIPE-1")
        prompts: list[str] = []
        swapped_fp = {"fp": ""}

        def _confirm(text: str) -> str:
            prompts.append(text)
            # Replace disk contents in place (same inode/device node/model/serial/size).
            # `cp` skips the holes. shutil.copyfile writes all 64 GB on a file system without
            # reflinks, such as ext4 on a CI runner.
            subprocess.run(["cp", "--sparse=always", str(p_b), str(p)], check=True)
            swapped_fp["fp"] = _sparse_disk_fingerprint(p)
            return "READER-WIPE-1"

        def _child(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        with pytest.raises(disks.DiskRefusalError, match="changed since it was shown"):
            writer.write_station(
                batch,
                device=p,
                wipe=True,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=lambda: [d],
                confirm_fn=_confirm,
                child_runner=_child,
                _allow_sparse_file_for_tests=True,
            )
        assert sid_a in prompts[0]
        assert _sparse_disk_fingerprint(p) == swapped_fp["fp"]
        p.unlink(missing_ok=True)
        p_b.unlink(missing_ok=True)

    def test_r1_comparison_runs_after_exclusive_open_and_before_unmount(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1 (M1): child opens exclusively, compares medium BEFORE unmounting, refuses on swap."""
        from _provision import disks, writer, writer_child

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Order Check",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "mounted.raw")
        before = _sparse_disk_fingerprint(p)

        # Case 1: mounted card A swapped for mounted card B (different label/size/mountpoint)
        # -> refused BEFORE umount is ever called!
        child_a = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=("/run/media/op/CARD_A",),
            is_swap=False,
            label="CARD_A",
            size_bytes=63 * 1000**3,
        )
        child_b = disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype="exfat",
            mountpoints=("/run/media/op/PHOTOS",),
            is_swap=False,
            label="PHOTOS",
            size_bytes=62 * 1000**3,
        )
        disk_a = _disk_info_for_sparse(p, children=(child_a,))
        disk_b = _disk_info_for_sparse(p, children=(child_b,))
        state = {"swapped": False}
        unmount_calls: list[list[str]] = []

        def _facts_swap() -> list[Any]:
            return [disk_b if state["swapped"] else disk_a]

        def _confirm_swap(_text: str) -> str:
            state["swapped"] = True
            return "y"

        def _spy_umount(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            unmount_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _child_swap(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            return writer_child.execute_write_plan(
                writer_child.load_write_plan(plan_path),
                facts_reader=_facts_swap,
                unmount_runner=_spy_umount,
                _allow_sparse_file_for_tests=True,
            )

        with pytest.raises(disks.DiskRefusalError, match="changed since it was shown"):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=_facts_swap,
                confirm_fn=_confirm_swap,
                child_runner=_child_swap,
                _allow_sparse_file_for_tests=True,
            )
        assert unmount_calls == [], f"umount ran before comparison: {unmount_calls}"
        assert _sparse_disk_fingerprint(p) == before

        # Case 2: unswapped mounted card -> verify exact call order inside child:
        # O_EXCL open -> medium comparison (probe/facts) -> umount!
        p2 = _make_sparse_disk(tmp_path / "order.raw")
        child_a_unmounted = disks.DiskChild(
            path=child_a.path,
            name=child_a.name,
            node_type=child_a.node_type,
            fstype=child_a.fstype,
            mountpoints=(),
            is_swap=child_a.is_swap,
            label=child_a.label,
            size_bytes=child_a.size_bytes,
        )
        d2_mounted = _disk_info_for_sparse(p2, children=(child_a,))
        d2_unmounted = _disk_info_for_sparse(p2, children=(child_a_unmounted,))
        order_log: list[str] = []
        in_child = {"active": False}
        unmounted = {"done": False}
        orig_open = os.open
        orig_probe = disks.probe_existing_station_data

        def _trace_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if (
                in_child["active"]
                and os.fspath(path) == str(p2.resolve())
                and (flags & os.O_EXCL)
                and (flags & os.O_RDWR)
            ):
                order_log.append("o_excl_open")
            return orig_open(path, flags, *args, **kwargs)

        def _trace_probe(path: Path, **kwargs: Any) -> Any:
            if in_child["active"] and str(path) == str(p2.resolve()):
                order_log.append("medium_probe")
            return orig_probe(path, **kwargs)

        def _facts_ok() -> list[Any]:
            return [d2_unmounted] if unmounted["done"] else [d2_mounted]

        def _trace_umount(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            order_log.append("umount")
            unmounted["done"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _child_ok(plan_path: Path, **_k: Any) -> writer_child.WriteResult:
            in_child["active"] = True
            try:
                return writer_child.execute_write_plan(
                    writer_child.load_write_plan(plan_path),
                    facts_reader=_facts_ok,
                    unmount_runner=_trace_umount,
                    _allow_sparse_file_for_tests=True,
                )
            finally:
                in_child["active"] = False

        monkeypatch.setattr(os, "open", _trace_open)
        monkeypatch.setattr(disks, "probe_existing_station_data", _trace_probe)
        writer.write_station(
            batch,
            device=p2,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            facts_reader=_facts_ok,
            confirm_fn=lambda _p: "y",
            child_runner=_child_ok,
            _allow_sparse_file_for_tests=True,
        )
        assert "o_excl_open" in order_log
        assert "medium_probe" in order_log
        assert "umount" in order_log
        assert order_log.index("o_excl_open") < order_log.index("medium_probe"), order_log
        assert order_log.index("medium_probe") < order_log.index("umount"), order_log
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)


class TestPv4tReviewFindingsR1ToR6:
    """R1-R6 (pv3c review L1-L6): pre-write refusals, truthful token state, EBUSY, early URL."""

    @staticmethod
    def _child_for(disk_obj: Any, **kw: Any) -> Any:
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

    def test_pv4t_r1_staging_failure_after_started_is_a_refusal(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1 (L1, probe p1): staging failure after started marks refused and revokes token."""
        from _provision import staging, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Stage Fail",))
        p = _make_sparse_disk(tmp_path / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")
        before = _sparse_disk_fingerprint(p)
        orig = staging.stage_station
        st = {"n": 0}

        def _boom(*a: Any, **k: Any) -> Any:
            if st["n"] == 0:
                st["n"] = 1
                raise staging.StagingError("staging directory could not be created")
            return orig(*a, **k)

        monkeypatch.setattr(staging, "stage_station", _boom)
        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(staging.StagingError):
            writer.write_station(
                batch, device=p, facts_reader=lambda: [d], child_runner=self._child_for(d), **base
            )
        assert _sparse_disk_fingerprint(p) == before
        live = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert live == [], f"token not revoked after pre-write staging failure: {live}"

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert not any("CARD-A" in m for m in msgs), (
            f"untouched CARD-A named as interrupted: {msgs}"
        )
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_pv4t_r1_child_facts_timeout_before_first_byte_is_a_refusal(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R1 (L1, probe p2): reader timeout in child before clearing table is a refusal."""
        from _provision import disks, writer

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Facts Timeout",)
        )
        p = _make_sparse_disk(tmp_path / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")
        before = _sparse_disk_fingerprint(p)

        def _facts_boom() -> list[Any]:
            raise subprocess.TimeoutExpired(["lsblk"], 120.0)

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=self._child_for(_facts_boom),
                **base,
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert not any("CARD-A" in m for m in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_pv4t_r1_cancelled_second_sudo_is_a_refusal(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R1 (L1): cancelled/refused second sudo before child writes is a refusal."""
        from _provision import disks, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Sudo Cancel",))
        p = _make_sparse_disk(tmp_path / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")
        before = _sparse_disk_fingerprint(p)

        def _cancelled_sudo(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(
                cmd, 1, b"", b"sudo: 3 incorrect password attempts\n"
            )

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=lambda plan_path, redactor=None, progress_fn=None: (
                    writer.run_sudo_writer_child(
                        plan_path,
                        redactor=redactor,
                        progress_fn=progress_fn,
                        runner=_cancelled_sudo,
                    )
                ),
                **base,
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert not any("CARD-A" in m for m in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_pv4t_r1_ctrl_c_before_child_started_is_a_refusal(
        self, tmp_path: Path, real_fleet_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1 (L1): Ctrl-C before child starts revokes token; medium not marked interrupted."""
        from _provision import staging, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("CtrlC Pre",))
        p = _make_sparse_disk(tmp_path / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")
        before = _sparse_disk_fingerprint(p)
        orig = staging.stage_station
        st = {"n": 0}

        def _ctrl_c(*a: Any, **k: Any) -> Any:
            if st["n"] == 0:
                st["n"] = 1
                raise KeyboardInterrupt("operator Ctrl-C during staging")
            return orig(*a, **k)

        monkeypatch.setattr(staging, "stage_station", _ctrl_c)
        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(KeyboardInterrupt):
            writer.write_station(
                batch, device=p, facts_reader=lambda: [d], child_runner=self._child_for(d), **base
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert not any("CARD-A" in m for m in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_pv4t_r1_ctrl_c_after_child_started_stays_interrupted_write(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R1 (L1): Ctrl-C after table is cleared stays an interrupted write."""
        from _provision import writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("CtrlC Post",))
        p = _make_sparse_disk(tmp_path / "a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")

        def _ctrl_c_after_clear(point: str) -> None:
            if point == "after_clear_table":
                raise KeyboardInterrupt("operator Ctrl-C after clear")

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(KeyboardInterrupt):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=self._child_for(d, _step_hook=_ctrl_c_after_clear),
                **base,
            )
        # Interrupted write keeps its token until retry and names CARD-A when retrying on CARD-B.
        live_before = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live_before) == 1

        p2 = _make_sparse_disk(tmp_path / "b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        res = writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert any("CARD-A" in m for m in msgs), f"interrupted CARD-A not named on retry: {msgs}"
        live_after = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(live_after) == 1
        assert live_after[0]["id"] == res.token_id
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_pv4t_r2_lost_post_on_finished_medium_names_station_state_and_existing_command(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """R2 (L2) & L4: message after lost POST is truthful, path-safe, and `enrol` clears it."""
        from _provision import fleet_client, writer, writer_child

        real = _asgi_transport(real_fleet_client)

        def _lose_post(
            m: str, u: str, h: Mapping[str, str], b: bytes | None, t: float
        ) -> tuple[int, Mapping[str, str], bytes]:
            r = real(m, u, h, b, t)
            if m == "POST":
                raise fleet_client.FleetUnavailableError("timeout")
            return r

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Lost Done",))
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        msgs: list[str] = []
        r1 = writer.write_station(
            batch,
            device=p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_lose_post,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            child_runner=self._child_for(d),
            progress_fn=msgs.append,
            _allow_sparse_file_for_tests=True,
        )
        assert r1.token_may_exist_on_server is True
        stray_tokens = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert len(stray_tokens) == 1
        stray_token_id = stray_tokens[0]["id"]

        combined = "\n".join(msgs)
        combined_without_path = combined.replace(str(batch), "<batch>")
        # Must NOT make the false unconditional claim that "the next run will revoke it".
        assert "the next run will revoke" not in combined_without_path.lower(), combined
        # Must name the station, the token's state, and the command that ends it (`enrol`).
        assert "Lost Done" in combined_without_path, combined
        assert r1.station_id in combined_without_path, combined
        assert (
            "pending" in combined_without_path.lower()
            and "token may exist" in combined_without_path.lower()
        ), combined
        assert "enrol" in combined_without_path.lower(), combined
        assert "retire" not in combined_without_path.lower(), combined

        # Follow up with the named command (`enrol`): it must revoke the stray token and
        # leave exactly one fresh live token on the server.
        def _enrol_child(plan_path: Path, **_kw: Any) -> writer_child.EnrolResult:
            return writer_child.execute_enrol_plan(
                writer_child.load_enrol_plan(plan_path),
                facts_reader=lambda: [d],
                _allow_sparse_file_for_tests=True,
            )

        enrol_res = writer.enrol_station(
            batch,
            station_name="Lost Done",
            device=p,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=real,
            facts_reader=lambda: [d],
            confirm_fn=lambda _p: "y",
            enrol_child_runner=_enrol_child,
            _allow_sparse_file_for_tests=True,
        )
        live_after = real_fleet_client.get("/api/v1/station-tokens").json()["items"]
        assert [t["id"] for t in live_after] == [enrol_res.token_id]
        assert enrol_res.token_id != stray_token_id
        p.unlink(missing_ok=True)

    @staticmethod
    def _mounted_child(
        label: str, mount: str, size: int = 63 * 1000**3, fstype: str = "exfat"
    ) -> Any:
        from _provision import disks

        return disks.DiskChild(
            path="/dev/sdb1",
            name="sdb1",
            node_type="part",
            fstype=fstype,
            mountpoints=(mount,) if mount else (),
            is_swap=False,
            label=label,
            size_bytes=size,
        )

    def _run_deferred_oexcl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_umount: Any
    ) -> tuple[Any, list[str], bool]:
        import errno

        from _provision import writer

        built, cache, batch, sec = _setup_batch_and_cache(
            tmp_path, station_names=("Deferred",), with_fleet=False
        )
        p = _make_sparse_disk(tmp_path / "d.raw")
        mounted = _disk_info_for_sparse(
            p, children=(self._mounted_child("CARD_A", "/run/media/op/A"),)
        )
        later = _disk_info_for_sparse(p, children=after_umount)
        st = {"unmounted": False}
        log: list[str] = []
        orig_open = os.open

        def _open(path: Any, flags: int, *a: Any, **k: Any) -> int:
            if os.fspath(path) == str(p.resolve()) and (flags & os.O_EXCL) and (flags & os.O_RDWR):
                if not st["unmounted"]:
                    log.append("o_excl_ebusy")
                    raise OSError(errno.EBUSY, "Device or resource busy")
                log.append("o_excl_ok")
            return orig_open(path, flags, *a, **k)

        def _umount(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[bytes]:
            log.append("umount")
            st["unmounted"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        monkeypatch.setattr(os, "open", _open)

        def _facts() -> list[Any]:
            return [later if st["unmounted"] else mounted]

        before = _sparse_disk_fingerprint(p)
        res: Any
        try:
            res = writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=_facts,
                confirm_fn=lambda _p: "y",
                child_runner=self._child_for(_facts, unmount_runner=_umount),
                _allow_sparse_file_for_tests=True,
            )
        except Exception as exc:
            res = exc
        untouched = _sparse_disk_fingerprint(p) == before
        p.unlink(missing_ok=True)
        return res, log, untouched

    def test_pv4t_r3_mounted_block_device_defers_o_excl_and_completes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R3 (L3, probe p3a): automounted card answering EBUSY completes in order."""
        res, log, untouched = self._run_deferred_oexcl(
            tmp_path, monkeypatch, (self._mounted_child("CARD_A", ""),)
        )
        assert not isinstance(res, Exception), res
        assert log[:3] == ["o_excl_ebusy", "umount", "o_excl_ok"], log
        assert not untouched

    def test_pv4t_r3_medium_changed_during_unmount_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R3 (L3, probe p3b): partitions changing during unmount are refused."""
        from _provision import disks

        other = (self._mounted_child("PHOTOS", "", size=31 * 1000**3, fstype="ext4"),)
        res, _log, untouched = self._run_deferred_oexcl(tmp_path, monkeypatch, other)
        assert isinstance(res, disks.DiskRefusalError), res
        assert "changed since it was shown" in str(res)
        assert untouched

    def test_pv4t_r5_invalid_fleet_admin_url_refused_before_confirmation_and_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5 (L5): bad fleet admin URL fails before disk confirmation and secret lookup."""
        from _provision import fleet_client, writer

        built, cache, batch, _sec = _setup_batch_and_cache(tmp_path, station_names=("Early URL",))
        p = _make_sparse_disk(tmp_path / "d.raw")
        d = _disk_info_for_sparse(p)
        secret_called = False
        confirm_called = False

        marker_sec = tmp_path / "secret_spy.py"
        spy_file = tmp_path / "secret_ran"
        marker_sec.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\n"
            f"Path({str(spy_file)!r}).write_text('ran')\n",
            encoding="utf-8",
        )
        marker_sec.chmod(0o700)

        def _confirm(_prompt: str) -> str:
            nonlocal confirm_called
            confirm_called = True
            return "y"

        # Case 1: invalid URL via CLI argument.
        with pytest.raises(fleet_client.FleetError, match="https"):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(marker_sec)],
                fleet_admin_url="http://fleet-admin.example.invalid",
                facts_reader=lambda: [d],
                confirm_fn=_confirm,
                child_runner=self._child_for(d),
                _allow_sparse_file_for_tests=True,
            )
        assert not confirm_called, "confirm_fn must not be called for invalid fleet admin URL"
        assert not spy_file.exists(), "secret helper must not run for invalid fleet admin URL"

        # Case 2: invalid URL via environment variable.
        monkeypatch.setenv("SILVASONIC_FLEET_ADMIN_URL", "http://fleet-admin.example.invalid")
        with pytest.raises(fleet_client.FleetError, match="https"):
            writer.write_station(
                batch,
                device=p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(marker_sec)],
                facts_reader=lambda: [d],
                confirm_fn=_confirm,
                child_runner=self._child_for(d),
                _allow_sparse_file_for_tests=True,
            )
        assert not confirm_called
        assert not spy_file.exists() and not secret_called
        p.unlink(missing_ok=True)

    def test_f4_real_sigint_during_staging_in_child_process_is_a_refusal(
        self, tmp_path: Path
    ) -> None:
        """F4 (medium, probe p5): real SIGINT while staging runs cleanup, revokes token, refuses."""
        import signal

        from _provision import ledger, writer
        from silvasonic.fleet.app import create_app
        from silvasonic.fleet.settings import FleetServerSettings

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("SigInt Pre",))
        p = _make_sparse_disk(tmp_path / "sigint_a.raw")
        before = _sparse_disk_fingerprint(p)
        db_path = tmp_path / "fleet.sqlite3"
        repo_root = Path(__file__).resolve().parents[2]
        prov_dir = repo_root / "deploy" / "provision"
        layout_dir = repo_root / "deploy" / "layout"

        helper = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(prov_dir)!r})
sys.path.insert(0, {str(layout_dir)!r})
sys.path.insert(0, {str(repo_root)!r})
from fastapi.testclient import TestClient
from silvasonic.fleet.app import create_app
from silvasonic.fleet.settings import FleetServerSettings
from _provision import disks, staging, writer

app = create_app(
    FleetServerSettings(
        DB_PATH=Path({str(db_path)!r}),
        ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
    )
)
disk_path = Path({str(p)!r})
st = disk_path.stat()
disk = disks.DiskInfo(
    name="sdb",
    path=str(disk_path),
    real_path=str(disk_path.resolve()),
    size_bytes=st.st_size,
    tran="usb",
    removable=True,
    disk_type="disk",
    model="Test USB",
    serial="CARD-A",
    st_rdev=st.st_rdev,
    st_ino=st.st_ino,
    is_block_device=False,
    is_regular_file=True,
)

def _slow_keys(ssh_dir, *a, **k):
    root_dir = ssh_dir.parents[2]
    print(f"READY {{root_dir}}", flush=True)
    for _ in range(600):
        time.sleep(0.05)
    raise RuntimeError("did not receive SIGINT")

staging._generate_ssh_host_keys = _slow_keys

with TestClient(app) as client:
    def _tr(method, url, headers, body, timeout_s):
        from urllib.parse import urlsplit
        parts = urlsplit(url)
        target = parts.path + (f"?{{parts.query}}" if parts.query else "")
        req_headers = dict(headers)
        if parts.hostname:
            req_headers["host"] = parts.hostname
        resp = client.request(method, target, headers=req_headers, content=body)
        return resp.status_code, dict(resp.headers), resp.content

    writer.write_station(
        Path({str(batch)!r}),
        device=disk_path,
        keyring_path=Path({str(built.keyring_path)!r}),
        cache_dir=Path({str(cache)!r}),
        secret_command=[{str(sec)!r}],
        fleet_admin_url="https://fleet-admin.example.invalid",
        fleet_transport=_tr,
        facts_reader=lambda: [disk],
        confirm_fn=lambda _p: "y",
        _allow_sparse_file_for_tests=True,
    )
"""
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.Popen(
            [sys.executable, "-c", helper],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdout is not None
        ready_line = ""
        for raw_line in proc.stdout:
            if raw_line.startswith("READY "):
                ready_line = raw_line.strip()
                break
        err_out = proc.stderr.read() if proc.stderr and not ready_line.startswith("READY ") else ""
        assert ready_line.startswith("READY "), f"unexpected child output: {ready_line!r} {err_out}"
        staged_root = Path(ready_line.split(" ", 1)[1])
        assert staged_root.is_dir()

        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=15.0)
        assert proc.returncode != 0
        assert not staged_root.exists(), "staged RAM directory was not cleaned up on SIGINT"
        assert _sparse_disk_fingerprint(p) == before

        # Re-open fleet DB: the minted token MUST have been revoked by pre-write refusal cleanup!
        app_check = create_app(
            FleetServerSettings(
                DB_PATH=db_path,
                ADMIN_HOSTNAMES="fleet-admin.example.invalid,localhost,127.0.0.1",
            )
        )
        with TestClient(
            app_check,
            base_url="https://fleet-admin.example.invalid",
            follow_redirects=False,
        ) as check_client:
            live_tokens = check_client.get("/api/v1/station-tokens").json()["items"]
            assert live_tokens == [], f"token not revoked on real SIGINT: {live_tokens}"

            # Started attempt MUST be marked refused and retry on CARD-B must NOT warn CARD-A.
            lp = ledger.ledger_path_for_batch(batch)
            evs = ledger.read_ledger(lp)
            assert len(evs) == 1 and evs[0].event == "started" and evs[0].attempt_id is not None
            claims_doc = json.loads(ledger._claims_path_for_ledger(lp).read_text(encoding="utf-8"))
            assert evs[0].attempt_id in claims_doc["SigInt Pre"]["refused_started_attempt_ids"]

            p2 = _make_sparse_disk(tmp_path / "sigint_b.raw")
            d2 = _disk_info_for_sparse(p2, serial="CARD-B")
            msgs: list[str] = []
            writer.write_station(
                batch,
                device=p2,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_asgi_transport(check_client),
                facts_reader=lambda: [d2],
                confirm_fn=lambda _p: "y",
                child_runner=self._child_for(d2),
                progress_fn=msgs.append,
                _allow_sparse_file_for_tests=True,
            )
            assert not any("CARD-A" in m for m in msgs), msgs
            p2.unlink(missing_ok=True)
        p.unlink(missing_ok=True)

    def test_f4_ctrl_c_at_second_sudo_prompt_is_a_refusal(
        self, tmp_path: Path, real_fleet_client: TestClient
    ) -> None:
        """F4 (medium, probe p4): Ctrl-C at second sudo prompt revokes token and marks refused."""
        from _provision import ledger, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Sudo CtrlC",))
        p = _make_sparse_disk(tmp_path / "sudo_a.raw")
        d = _disk_info_for_sparse(p, serial="CARD-A")
        before = _sparse_disk_fingerprint(p)

        def _sudo_ctrl_c(*_a: Any, **_k: Any) -> Any:
            raise KeyboardInterrupt("operator pressed Ctrl-C at sudo password prompt")

        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            confirm_fn=lambda _p: "y",
            _allow_sparse_file_for_tests=True,
        )
        with pytest.raises(KeyboardInterrupt):
            writer.write_station(
                batch,
                device=p,
                facts_reader=lambda: [d],
                child_runner=lambda plan_path, **kw: writer.run_sudo_writer_child(
                    plan_path, runner=_sudo_ctrl_c, **kw
                ),
                **base,
            )
        assert _sparse_disk_fingerprint(p) == before
        assert real_fleet_client.get("/api/v1/station-tokens").json()["items"] == []
        lp = ledger.ledger_path_for_batch(batch)
        evs = ledger.read_ledger(lp)
        assert len(evs) == 1 and evs[0].event == "started" and evs[0].attempt_id is not None
        claims_doc = json.loads(ledger._claims_path_for_ledger(lp).read_text(encoding="utf-8"))
        assert evs[0].attempt_id in claims_doc["Sudo CtrlC"]["refused_started_attempt_ids"]

        p2 = _make_sparse_disk(tmp_path / "sudo_b.raw")
        d2 = _disk_info_for_sparse(p2, serial="CARD-B")
        msgs: list[str] = []
        writer.write_station(
            batch,
            device=p2,
            facts_reader=lambda: [d2],
            child_runner=self._child_for(d2),
            progress_fn=msgs.append,
            **base,
        )
        assert not any("CARD-A" in m for m in msgs), msgs
        p.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    @pytest.mark.parametrize("mode", ["write", "replace"])
    def test_l3_refused_mark_survives_declined_retry_on_write_and_replace(
        self, tmp_path: Path, real_fleet_client: TestClient, mode: str
    ) -> None:
        """L3 (review 2, probes q6/q6b): refused mark survives a declined retry before started."""
        from _provision import disks, writer

        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Refuse Keep",))
        base: dict[str, Any] = dict(
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_asgi_transport(real_fleet_client),
            _allow_sparse_file_for_tests=True,
        )
        field_path: Path | None = None
        if mode == "replace":
            field_path = _make_sparse_disk(tmp_path / "field.raw")
            field_disk = _disk_info_for_sparse(field_path, serial="FIELD-1")
            writer.write_station(
                batch,
                device=field_path,
                facts_reader=lambda: [field_disk],
                confirm_fn=lambda _p: "y",
                child_runner=self._child_for(field_disk),
                **base,
            )

        p_a = _make_sparse_disk(tmp_path / f"{mode}_a.raw")
        d_a = _disk_info_for_sparse(p_a, serial="CARD-A")

        def _refuse_before_clear(point: str) -> None:
            if point == "before_clear_table":
                raise disks.DiskRefusalError(disks.RULE_PRE_WRITE, "busy reader before clear")

        def _call_cmd(
            disk_p: Path,
            disk_d: Any,
            *,
            confirm_ans: str,
            step_hook: Any = None,
            progress: Any = None,
        ) -> Any:
            if mode == "replace":
                return writer.replace_station(
                    batch,
                    station_name="Refuse Keep",
                    device=disk_p,
                    facts_reader=lambda: [disk_d],
                    confirm_fn=lambda _p: confirm_ans,
                    child_runner=self._child_for(disk_d, _step_hook=step_hook),
                    progress_fn=progress,
                    **base,
                )
            return writer.write_station(
                batch,
                device=disk_p,
                facts_reader=lambda: [disk_d],
                confirm_fn=lambda _p: confirm_ans,
                child_runner=self._child_for(disk_d, _step_hook=step_hook),
                progress_fn=progress,
                **base,
            )

        # 1. Refused before first byte on CARD-A.
        with pytest.raises(disks.DiskRefusalError):
            _call_cmd(p_a, d_a, confirm_ans="y", step_hook=_refuse_before_clear)

        # 2. Next run declined at confirmation (stops before `started` -> releases reservation).
        with pytest.raises(writer.WriteAbortedError):
            _call_cmd(p_a, d_a, confirm_ans="n")

        # 3. Third run on CARD-B succeeds and MUST NOT warn that untouched CARD-A was interrupted!
        p_b = _make_sparse_disk(tmp_path / f"{mode}_b.raw")
        d_b = _disk_info_for_sparse(p_b, serial="CARD-B")
        msgs: list[str] = []
        _call_cmd(p_b, d_b, confirm_ans="y", progress=msgs.append)
        assert not any("CARD-A" in m for m in msgs), msgs

        p_a.unlink(missing_ok=True)
        p_b.unlink(missing_ok=True)
        if field_path is not None:
            field_path.unlink(missing_ok=True)

    def test_l4_sudo_popen_branch_distinguishes_pre_write_refusal_from_interrupted_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4 (review 2, probe q5): real Popen branch uses CHILD_WRITE_STARTED_MARKER accurately."""
        import io

        from _provision import disks, writer, writer_child

        marker = writer_child.CHILD_WRITE_STARTED_MARKER
        dummy_plan = tmp_path / "plan.json"
        dummy_plan.write_text("{}", encoding="utf-8")

        class _FakeStderr:
            def __init__(self, lines: list[bytes], *, interrupt_after: int | None = None) -> None:
                self._lines = list(lines)
                self._interrupt_after = interrupt_after
                self._index = 0

            def __iter__(self) -> Any:
                return self

            def __next__(self) -> bytes:
                if self._interrupt_after is not None and self._index == self._interrupt_after:
                    raise KeyboardInterrupt("operator Ctrl-C")
                if self._index >= len(self._lines):
                    raise StopIteration
                val = self._lines[self._index]
                self._index += 1
                return val

        class _FakePopen:
            def __init__(
                self,
                stderr_lines: list[bytes],
                *,
                returncode: int = 1,
                interrupt_after: int | None = None,
            ) -> None:
                self.stdout = io.BytesIO(b"")
                self.stderr = _FakeStderr(stderr_lines, interrupt_after=interrupt_after)
                self.returncode = returncode
                self.terminated = False
                self._alive = True

            def __enter__(self) -> _FakePopen:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def poll(self) -> int | None:
                return None if self._alive else self.returncode

            def terminate(self) -> None:
                self.terminated = True
                self._alive = False

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                self._alive = False
                return self.returncode

        with monkeypatch.context() as mp:
            # 1. Exit 1 WITHOUT marker -> DiskRefusalError (pre-write refusal).
            mp.setattr(
                subprocess,
                "Popen",
                lambda *_a, **_k: _FakePopen([b"sudo: a password is required\n"], returncode=1),
            )
            with pytest.raises(disks.DiskRefusalError) as exc1:
                writer.run_sudo_writer_child(dummy_plan)
            assert exc1.value.rule == disks.RULE_PRE_WRITE

            # 2. Exit 1 WITH marker -> WriteError (interrupted write), marker hidden from progress.
            seen_progress: list[str] = []
            mp.setattr(
                subprocess,
                "Popen",
                lambda *_a, **_k: _FakePopen(
                    [f"{marker}\n".encode(), b"bootsel: 512 MiB\n", b"I/O error\n"],
                    returncode=1,
                ),
            )
            with pytest.raises(writer.WriteError, match="I/O error"):
                writer.run_sudo_writer_child(dummy_plan, progress_fn=seen_progress.append)
            assert marker not in seen_progress
            assert "bootsel: 512 MiB" in seen_progress

            # 3. KeyboardInterrupt BEFORE marker -> PreWriteInterruptError (pre-write refusal).
            p_pre = _FakePopen([b"waiting...\n"], interrupt_after=1)
            mp.setattr(subprocess, "Popen", lambda *_a, **_k: p_pre)
            with pytest.raises(writer_child.PreWriteInterruptError):
                writer.run_sudo_writer_child(dummy_plan)
            assert p_pre.terminated

            # 4. KeyboardInterrupt AFTER marker -> plain KeyboardInterrupt (not pre-write).
            p_post = _FakePopen([f"{marker}\n".encode(), b"writing...\n"], interrupt_after=2)
            mp.setattr(subprocess, "Popen", lambda *_a, **_k: p_post)
            with pytest.raises(KeyboardInterrupt) as exc4:
                writer.run_sudo_writer_child(dummy_plan)
            assert not isinstance(exc4.value, writer_child.PreWriteInterruptError)
            assert p_post.terminated

        # 5. Child `execute_write_plan` emits CHILD_WRITE_STARTED_MARKER right before clear_table
        #    and does NOT emit it when refused before clearing the table (kills m1b).
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("Marker Box",))
        disk_p = _make_sparse_disk(tmp_path / "marker.raw")
        disk_d = _disk_info_for_sparse(disk_p, serial="MARKER-1")
        refused_lines: list[str] = []

        def _refuse_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk_d],
                progress_fn=refused_lines.append,
                _allow_sparse_file_for_tests=True,
                _step_hook=lambda pt: (
                    (_ for _ in ()).throw(disks.DiskRefusalError(disks.RULE_PRE_WRITE, "pre"))
                    if pt == "before_clear_table"
                    else None
                ),
            )

        with pytest.raises(disks.DiskRefusalError):
            writer.write_station(
                batch,
                device=disk_p,
                keyring_path=built.keyring_path,
                cache_dir=cache,
                secret_command=[str(sec)],
                facts_reader=lambda: [disk_d],
                confirm_fn=lambda _p: "y",
                child_runner=_refuse_child,
                _allow_sparse_file_for_tests=True,
            )
        assert marker not in refused_lines

        ok_lines: list[str] = []

        def _ok_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [disk_d],
                progress_fn=ok_lines.append,
                _allow_sparse_file_for_tests=True,
            )

        writer.write_station(
            batch,
            device=disk_p,
            keyring_path=built.keyring_path,
            cache_dir=cache,
            secret_command=[str(sec)],
            facts_reader=lambda: [disk_d],
            confirm_fn=lambda _p: "y",
            child_runner=_ok_child,
            _allow_sparse_file_for_tests=True,
        )
        assert marker in ok_lines
        disk_p.unlink(missing_ok=True)

    def test_l3_cli_ctrl_c_stderr_distinguishes_untouched_medium_from_interrupted_write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L3 (review 3): CLI stderr distinguishes untouched medium from interrupted write."""
        import provision as provision_cli
        from _provision import staging, writer, writer_child

        dummy_batch = tmp_path / "batch.toml"
        dummy_batch.write_text("", encoding="utf-8")

        # 1. Pre-write Ctrl-C (PreWriteInterruptError) -> rc 130, tells operator medium untouched.
        def _raise_pre_write(*_a: Any, **_k: Any) -> Any:
            raise writer_child.PreWriteInterruptError("cancelled at sudo prompt")

        with monkeypatch.context() as mp:
            mp.setattr(writer, "write_station", _raise_pre_write)
            rc_pre = provision_cli.main(["write", str(dummy_batch)])
        err_pre = capsys.readouterr().err
        assert rc_pre == 130
        assert "untouched" in err_pre.lower(), err_pre
        assert "incomplete" not in err_pre.lower(), err_pre

        # 2. Mid-write Ctrl-C (plain KeyboardInterrupt) -> rc 130, warns medium may be incomplete.
        def _raise_mid_write(*_a: Any, **_k: Any) -> Any:
            raise KeyboardInterrupt("operator Ctrl-C after clear")

        with monkeypatch.context() as mp:
            mp.setattr(writer, "write_station", _raise_mid_write)
            rc_mid = provision_cli.main(["write", str(dummy_batch)])
        err_mid = capsys.readouterr().err
        assert rc_mid == 130
        assert err_mid != err_pre, f"stderr identical for pre- and post-clear Ctrl-C: {err_mid!r}"
        assert "incomplete" in err_mid.lower(), err_mid
        assert "untouched" not in err_mid.lower(), err_mid

        # 3. Pre-child KeyboardInterrupt inside write_station (e.g. during staging) is surfaced
        #    as PreWriteInterruptError so provision.py reports the medium untouched.
        built, cache, batch, sec = _setup_batch_and_cache(tmp_path, station_names=("CtrlC Box",))
        p = _make_sparse_disk(tmp_path / "ctrlc.raw")
        d = _disk_info_for_sparse(p, serial="CTRLC-1")

        def _ctrl_c_in_stage(*_a: Any, **_k: Any) -> Any:
            raise KeyboardInterrupt("operator Ctrl-C during staging")

        with monkeypatch.context() as mp:
            mp.setattr(staging, "stage_station", _ctrl_c_in_stage)
            with pytest.raises(writer_child.PreWriteInterruptError):
                writer.write_station(
                    batch,
                    device=p,
                    keyring_path=built.keyring_path,
                    cache_dir=cache,
                    secret_command=[str(sec)],
                    facts_reader=lambda: [d],
                    confirm_fn=lambda _p: "y",
                    child_runner=self._child_for(d),
                    _allow_sparse_file_for_tests=True,
                )
        p.unlink(missing_ok=True)
