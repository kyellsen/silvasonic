"""Real-image A/B slot rehearsal on the Pi 5 firmware stand-in rig (ADR-0044 §5.7, AB3b).

Exercises the built read-only slot image (`scripts/build_image.py`) and the real
slot switcher (`deploy/slot/`) on a 6-partition ADR-0044 §5.2 GPT disk with the
virtual USB microphone (`vm-usb-mic.service`, never named `silvasonic-*`) and
real Recorder:

- Case 1: Read-only boot, no failed units, no ``Read-only file system`` lines,
  cgroup memory controller + ``accept_station.py`` resource check, fixed
  account numbers, enablement links, absent installer records, empty underlying
  ``/etc/silvasonic`` and ``/var/lib/silvasonic`` — all read inside the booted
  guest — plus all four controls.
- Case 2: Every non-``image``/non-``absent`` row of ``deploy/image/persistence.tsv``
  survives a slot switch (A -> B), failing on any unknown row, plus the
  missing-bind control.
- Case 3: Signed local update across a higher schema head (steps 1 to 10),
  database migrated, older set-aside databases pruned, plus the no-commit
  control returning to the old slot.
- Case 7: Unsigned, foreign-signed, and tampered bundles refused with zero
  sectors changed outside ``data`` (``diff_disk_sectors``), plus the skipped
  check control.
- Case 8: ``autoboot.txt`` both contents, exact single-sector block diff of one
  commit, missing/garbage repair, partition-walk boot into the wrong slot
  repaired and rebooted once, valid file mismatch where state follows without
  reboot, plus the guard-removed control.
- Case 13: Rollback to same schema head (confirmed, and made to fail leaving
  the database byte-for-byte identical), refusal on lower schema head and on
  legacy slot A, plus the refusal-removed control showing a marked row vanishes
  from the live database.

Prepare once with ``just build-vm-slots``; run offline with ``just test-vm-slots``
(parallel up to 4 guests at 2 GiB RAM each).
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    CASE1_REQUIRED_ENABLED_UNITS,
    FIXED_GIDS,
    FIXED_UIDS,
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    build_ssh_cmd,
    create_case_disk,
    diff_disk_sectors,
    ensure_ssh_keypair,
    evaluate_case1_guest_report,
    evaluate_case2_persistence,
    evaluate_case3_pruned_set_asides,
    evaluate_sshd_effective_policy,
    inject_root_files,
    mutate_boot_cmdline,
    mutate_root_fstab_remove_bind,
    parse_accept_station_resources,
    parse_iw_reg_country,
    read_fat_file,
    render_autoboot_txt,
    scan_vm_ssh_host_keys,
    validate_persistence_table_coverage,
    verify_pinned_ssh_login,
    write_bootsel_autoboot,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_STATION_DB = "/var/lib/silvasonic/database/silvasonic.db"


# ── Guest inspection helpers ──────────────────────────────────────────────────


def _collect_case1_guest_report(vm: SlotRehearsalVm) -> dict[str, Any]:
    """Read accounts, links, empty underlying mountpoints, cgroups, and health IN the guest."""
    fixed_uids = dict(FIXED_UIDS)
    fixed_gids = dict(FIXED_GIDS)
    req_links = dict(CASE1_REQUIRED_ENABLED_UNITS)
    probe = (
        "import grp, json, os, pwd, subprocess\n"
        "from pathlib import Path\n"
        "opts = subprocess.run(['findmnt', '-n', '-o', 'OPTIONS', '/'], "
        "capture_output=True, text=True, check=True).stdout.strip()\n"
        "failed_out = subprocess.run("
        "['systemctl', '--failed', '--no-legend', '--plain'], "
        "capture_output=True, text=True, check=False).stdout\n"
        "failed_units = [ln.split()[0] for ln in failed_out.splitlines() if ln.strip()]\n"
        "ro_j = subprocess.run("
        "['journalctl', '-b', '--no-pager', '-o', 'cat', '-g', 'Read-only file system'], "
        "capture_output=True, text=True, check=False).stdout\n"
        "ro_lines = [ln for ln in ro_j.splitlines() if 'Read-only file system' in ln]\n"
        "ctrl_path = Path('/sys/fs/cgroup/cgroup.controllers')\n"
        "controllers = ctrl_path.read_text(encoding='utf-8').strip() "
        "if ctrl_path.is_file() else ''\n"
        "accept_stdout = ''\n"
        "accept_rc = -1\n"
        "accept_present = False\n"
        "accept_py = Path('/opt/silvasonic/current/deploy/native/accept_station.py')\n"
        "if accept_py.is_file():\n"
        "    accept_present = True\n"
        "    ar = subprocess.run("
        "['python3', '-I', str(accept_py), '--skip-recorder', '--window', '5'], "
        "capture_output=True, text=True, check=False)\n"
        "    accept_stdout = ar.stdout\n"
        "    accept_rc = ar.returncode\n"
        "accounts = {}\n"
        f"for name in {sorted(fixed_uids)!r}:\n"
        "    try:\n"
        "        pw = pwd.getpwnam(name)\n"
        "        accounts[name] = {'uid': pw.pw_uid, 'gid': pw.pw_gid}\n"
        "    except KeyError:\n"
        "        accounts[name] = None\n"
        "groups = {}\n"
        f"for name in {sorted(fixed_gids)!r}:\n"
        "    try:\n"
        "        groups[name] = grp.getgrnam(name).gr_gid\n"
        "    except KeyError:\n"
        "        groups[name] = None\n"
        "view = Path('/run/case1-root-view')\n"
        "view.mkdir(parents=True, exist_ok=True)\n"
        "subprocess.run(['mount', '--bind', '-o', 'ro', '/', str(view)], check=True)\n"
        "try:\n"
        "    inst_records = [\n"
        "        p for p in ('/var/lib/silvasonic-install', '/opt/silvasonic/previous')\n"
        "        if (view / p.lstrip('/')).exists() or (view / p.lstrip('/')).is_symlink()\n"
        "    ]\n"
        "    underlying = {}\n"
        "    for mp in ('/etc/silvasonic', '/var/lib/silvasonic'):\n"
        "        d = view / mp.lstrip('/')\n"
        "        underlying[mp] = (\n"
        "            sorted(p.name for p in d.iterdir()) if d.is_dir() else ['<missing>']\n"
        "        )\n"
        "finally:\n"
        "    subprocess.run(['umount', str(view)], check=False)\n"
        "enabled = {}\n"
        f"for unit, wants in {req_links!r}.items():\n"
        "    lp = Path('/etc/systemd/system') / wants / unit\n"
        "    ok_link = False\n"
        "    if lp.is_symlink():\n"
        "        raw_t = os.readlink(lp)\n"
        "        if raw_t != '/dev/null':\n"
        "            resolved = lp.resolve()\n"
        "            ok_link = resolved.is_file()\n"
        "    enabled[unit] = ok_link\n"
        "print(json.dumps({\n"
        "    'root_mount_options': opts,\n"
        "    'failed_units': failed_units,\n"
        "    'readonly_fs_journal_lines': ro_lines,\n"
        "    'cgroup_controllers': controllers,\n"
        "    'accept_present': accept_present,\n"
        "    'accept_stdout': accept_stdout,\n"
        "    'accept_rc': accept_rc,\n"
        "    'accounts': accounts,\n"
        "    'groups': groups,\n"
        "    'installer_records_exist': inst_records,\n"
        "    'underlying_mountpoints': underlying,\n"
        "    'enabled_links': enabled,\n"
        "}))\n"
    )
    res = vm.exec(["python3", "-I", "-B", "-c", probe], timeout=60.0, check=True)
    doc: dict[str, Any] = json.loads(res.stdout.strip())
    if doc.pop("accept_present", False):
        acc_ok, acc_detail = parse_accept_station_resources(
            str(doc.pop("accept_stdout", "")),
            returncode=int(doc.pop("accept_rc", -1)),
        )
    else:
        doc.pop("accept_stdout", None)
        doc.pop("accept_rc", None)
        acc_ok, acc_detail = False, "accept_station.py missing"
    doc["accept_resources_ok"] = acc_ok
    doc["accept_resources_detail"] = acc_detail
    return doc


def _read_db_info(vm: SlotRehearsalVm, db_path: str = _STATION_DB) -> dict[str, Any]:
    py = (
        "import json, sqlite3\n"
        f"con = sqlite3.connect('file:{db_path}?mode=ro', uri=True)\n"
        "try:\n"
        "    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]\n"
        "    ver = con.execute('PRAGMA user_version').fetchone()[0]\n"
        "    row = con.execute(\"SELECT value FROM settings WHERE section='station'\").fetchone()\n"
        "    sid = json.loads(row[0]).get('id') if row else None\n"
        "    m = con.execute(\n"
        "        \"SELECT value FROM settings WHERE section='ab3b_rollback_marker'\"\n"
        "    ).fetchone()\n"
        "    print(json.dumps({'integrity': integrity, 'user_version': ver, "
        "'station_id': sid, 'rollback_marker': m[0] if m else None}))\n"
        "finally:\n"
        "    con.close()\n"
    )
    res = vm.exec(
        ["runuser", "-u", "silvasonic", "--", "python3", "-I", "-B", "-c", py],
        check=True,
    )
    parsed: dict[str, Any] = json.loads(res.stdout.strip())
    return parsed


def _write_rollback_marker(vm: SlotRehearsalVm) -> None:
    """Commit one marked row to the live database, so that a restored older one shows itself."""
    vm.exec(
        [
            "runuser",
            "-u",
            "silvasonic",
            "--",
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import sqlite3\n"
                f"con = sqlite3.connect({_STATION_DB!r})\n"
                'con.execute("INSERT OR REPLACE INTO settings (section, value) '
                "VALUES ('ab3b_rollback_marker', '{\\\"marker\\\":true}')\")\n"
                "con.commit()\n"
                "con.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n"
                "con.close()\n"
            ),
        ],
        check=True,
    )


def _database_dir_names(vm: SlotRehearsalVm) -> list[str]:
    """List the database directory without the live file's sidecars: backups and set-asides."""
    parent = str(Path(_STATION_DB).parent)
    names = vm.exec(["ls", "-1A", parent], check=True).stdout.split()
    return sorted(n for n in names if not n.endswith(("-wal", "-shm")))


def _install_and_activate_bundle(
    vm: SlotRehearsalVm,
    bundle_path: Path,
    *,
    remote_name: str = "update.slot",
) -> None:
    remote = f"/data/update/bundles/{remote_name}"
    vm.exec(["mkdir", "-p", "/data/update/bundles"], check=True)
    vm.vm.copy_in(bundle_path, remote, durable=True)
    vm.slot_cmd("install", remote, timeout=600.0, check=True)
    vm.slot_cmd("activate", timeout=180.0, check=True)
    rec = vm.wait_for_exit(timeout=120.0)
    assert rec.exit_kind == "guest_reset", rec


def _collect_case2_observations(
    vm: SlotRehearsalVm,
    *,
    journal_marker: str,
    check_station_ssh: bool = True,
    pinned_host_keys: dict[str, str] | None = None,
    station_key_path: Path | None = None,
    old_station_key_path: Path | None = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Read every persistence.tsv item inside the currently booted slot."""
    py = (
        "import json, sqlite3, subprocess\n"
        "from pathlib import Path\n"
        "def _read(p):\n"
        "    fp = Path(p)\n"
        "    return fp.read_text(encoding='utf-8').strip() if fp.is_file() else None\n"
        "sid = None\n"
        f"db = Path({_STATION_DB!r})\n"
        "if db.is_file():\n"
        "    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)\n"
        "    try:\n"
        "        row = con.execute(\n"
        "            \"SELECT value FROM settings WHERE section='station'\"\n"
        "        ).fetchone()\n"
        "        sid = json.loads(row[0]).get('id') if row else None\n"
        "    finally:\n"
        "        con.close()\n"
        "wc_res = subprocess.run("
        "['systemctl', 'show', 'silvasonic-wifi-country.service', '--property=Result'], "
        "capture_output=True, text=True, check=False).stdout.strip()\n"
        "iw_out = subprocess.run(['/usr/sbin/iw', 'reg', 'get'], "
        "capture_output=True, text=True, check=False).stdout\n"
        "sshd_t = subprocess.run(['/usr/sbin/sshd', '-T', '-C', 'user=station'], "
        "capture_output=True, text=True, check=False).stdout\n"
        "boots_raw = subprocess.run(['journalctl', '--list-boots', '--no-pager'], "
        "capture_output=True, text=True, check=False).stdout\n"
        "boot_ids = [ln.split()[1] for ln in boots_raw.splitlines() if len(ln.split()) >= 2]\n"
        f"jm_out = subprocess.run(['journalctl', '--no-pager', '-g', {journal_marker!r}], "
        "capture_output=True, text=True, check=False).stdout\n"
        "swaps_p = Path('/proc/swaps')\n"
        "swaps = swaps_p.read_text(encoding='utf-8') if swaps_p.is_file() else ''\n"
        "swap_file_in_slot = any("
        "ln.split()[1] == 'file' for ln in swaps.splitlines()[1:] if len(ln.split()) >= 2)\n"
        "host_cmd = subprocess.run(['hostname'], capture_output=True, text=True, check=True)\n"
        "wifi_p = '/etc/NetworkManager/system-connections/case2-wifi.nmconnection'\n"
        "print(json.dumps({\n"
        "    'station_id': sid,\n"
        "    'data_root_marker': _read('/var/lib/silvasonic/case2-data-marker'),\n"
        "    'update_marker': _read('/data/update/case2-update-marker'),\n"
        "    'update_spool_marker': _read('/data/update-spool/case2-spool-marker'),\n"
        "    'wifi_profile': _read(wifi_p),\n"
        "    'nm_state_marker': _read('/var/lib/NetworkManager/case2-nm-marker'),\n"
        "    'rfkill_marker': _read('/var/lib/systemd/rfkill/case2-rfkill-marker'),\n"
        "    'wifi_country': _read('/data/host/wifi-country'),\n"
        "    'wifi_country_unit_ok': wc_res == 'Result=success',\n"
        "    'iw_reg_get': iw_out,\n"
        "    'sshd_t': sshd_t,\n"
        "    'home_marker': _read('/home/station/case2-home-marker'),\n"
        "    'hostname': host_cmd.stdout.strip(),\n"
        "    'timezone_file': _read('/data/host/timezone'),\n"
        "    'machine_id': _read('/etc/machine-id'),\n"
        "    'boot_id': _read('/proc/sys/kernel/random/boot_id'),\n"
        "    'journal_boot_ids': boot_ids,\n"
        f"    'journal_marker_found': {journal_marker!r} in jm_out,\n"
        "    'timesync_marker': _read('/var/lib/systemd/timesync/case2-timesync-marker'),\n"
        "    'caddy_marker': _read('/var/lib/caddy/case2-caddy-marker'),\n"
        "    'identity_marker': _read('/etc/silvasonic/case2-identity-marker'),\n"
        "    'swap_has_file_in_slot': swap_file_in_slot,\n"
        "}))\n"
    )
    res = vm.exec(["python3", "-I", "-B", "-c", py], check=True)
    obs: dict[str, Any] = json.loads(res.stdout.strip())
    obs["wifi_country_effective"] = parse_iw_reg_country(str(obs.pop("iw_reg_get", "")))
    sshd_t_out = str(obs.pop("sshd_t", ""))
    assert evaluate_sshd_effective_policy(sshd_t_out) == [], sshd_t_out
    # Read the SSH host keys sshd actually presents over TCP (M2, LV4).
    obs["ssh_served_host_keys"] = scan_vm_ssh_host_keys(vm.vm.ssh_port)
    active_station_key = station_key_path or vm.vm.ssh_key
    if pinned_host_keys is not None and work_dir is not None:
        obs["ssh_pinned_login_ok"] = verify_pinned_ssh_login(
            port=vm.vm.ssh_port,
            key_path=active_station_key,
            served_host_keys=pinned_host_keys,
            work_dir=work_dir,
            user="station",
        )
    if check_station_ssh:
        login_res = subprocess.run(
            build_ssh_cmd(
                port=vm.vm.ssh_port,
                key_path=active_station_key,
                remote_cmd=["id", "-un"],
                user="station",
            ),
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        sudo_res = subprocess.run(
            build_ssh_cmd(
                port=vm.vm.ssh_port,
                key_path=active_station_key,
                remote_cmd=["sudo", "-n", "id", "-u"],
                user="station",
            ),
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        obs["station_ssh_login_ok"] = (
            login_res.returncode == 0 and login_res.stdout.strip() == "station"
        )
        obs["station_sudo_ok"] = sudo_res.returncode == 0 and sudo_res.stdout.strip() == "0"
        if old_station_key_path is not None:
            old_res = subprocess.run(
                build_ssh_cmd(
                    port=vm.vm.ssh_port,
                    key_path=old_station_key_path,
                    remote_cmd=["id", "-un"],
                    user="station",
                ),
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            obs["old_station_key_refused"] = old_res.returncode != 0
    return obs


# ── Case 1 (R3, R9, R12) ─────────────────────────────────────────────────────


@pytest.mark.timeout(360)
def test_case_01_readonly_boot_and_controls(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 1 (R3): read-only boot verified inside the guest + all four controls."""
    # Positive proof on an instant QCOW2 overlay.
    disk_ok = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c1-ok.qcow2")
    vm = open_rehearsal_vm(disk_ok, case_name="case01-positive")
    plan = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan.partition_index, plan.tryboot) == (3, False)

    report = _collect_case1_guest_report(vm)
    assert evaluate_case1_guest_report(report) == [], json.dumps(report, indent=2)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    # Control 1a: a unit that writes into /etc -> Read-only file system + failed unit.
    disk_ro = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c1-ctrl-ro.raw", writable_raw=True
    )
    inject_root_files(
        disk_ro,
        "root-a",
        files={
            "/etc/systemd/system/vm-ctrl-ro-write.service": (
                b"[Unit]\nDescription=Control writing into ro /etc\n"
                b"[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo x > /etc/ro-probe'\n"
            ),
        },
        symlinks=[
            (
                "/etc/systemd/system/multi-user.target.wants/vm-ctrl-ro-write.service",
                "/etc/systemd/system/vm-ctrl-ro-write.service",
            ),
        ],
    )
    vm_ro = open_rehearsal_vm(disk_ro, case_name="case01-ctrl-ro-write")
    vm_ro.start(boot_timeout=180.0, wait_systemd=False)
    vm_ro.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    f_ro = evaluate_case1_guest_report(_collect_case1_guest_report(vm_ro))
    assert any("Read-only file system" in m for m in f_ro), f_ro
    assert any("vm-ctrl-ro-write.service" in m for m in f_ro), f_ro
    vm_ro.close()

    # Control 1b: build clean-up skipped -> installer record + secret under /etc/silvasonic.
    disk_clean = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c1-ctrl-cleanup.raw", writable_raw=True
    )
    inject_root_files(
        disk_clean,
        "root-a",
        files={
            "/var/lib/silvasonic-install/managed-host-files.json": b"{}\n",
            "/etc/silvasonic/leaked-secret": b"must-not-exist\n",
        },
    )
    vm_clean = open_rehearsal_vm(disk_clean, case_name="case01-ctrl-cleanup")
    vm_clean.start(boot_timeout=180.0, wait_systemd=True)
    f_clean = evaluate_case1_guest_report(_collect_case1_guest_report(vm_clean))
    assert any("installer records" in m for m in f_clean), f_clean
    assert any("/etc/silvasonic" in m for m in f_clean), f_clean
    vm_clean.close()

    # Control 1c: cgroup_disable=memory on cmdline -> memory controller + resource check fail.
    disk_cg = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c1-ctrl-cgroup.raw", writable_raw=True
    )
    mutate_boot_cmdline(
        disk_cg, "boot-a", "cmdline-a.txt", append_tokens=("cgroup_disable=memory",)
    )
    vm_cg = open_rehearsal_vm(disk_cg, case_name="case01-ctrl-cgroup")
    vm_cg.start(boot_timeout=180.0, wait_systemd=False)
    vm_cg.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    f_cg = evaluate_case1_guest_report(_collect_case1_guest_report(vm_cg))
    assert any("memory controller" in m for m in f_cg), f_cg
    assert any("accept_station.py resource check" in m for m in f_cg), f_cg
    vm_cg.close()

    # Control 1d: a unit that exits with an error -> failed unit caught.
    disk_fail = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c1-ctrl-unit-fail.raw", writable_raw=True
    )
    inject_root_files(
        disk_fail,
        "root-a",
        files={
            "/etc/systemd/system/vm-ctrl-exit-fail.service": (
                b"[Unit]\nDescription=Control exiting non-zero\n"
                b"[Service]\nType=oneshot\nExecStart=/bin/false\n"
            ),
        },
        symlinks=[
            (
                "/etc/systemd/system/multi-user.target.wants/vm-ctrl-exit-fail.service",
                "/etc/systemd/system/vm-ctrl-exit-fail.service",
            ),
        ],
    )
    vm_fail = open_rehearsal_vm(disk_fail, case_name="case01-ctrl-unit-fail")
    vm_fail.start(boot_timeout=180.0, wait_systemd=False)
    vm_fail.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    f_fail = evaluate_case1_guest_report(_collect_case1_guest_report(vm_fail))
    assert any("vm-ctrl-exit-fail.service" in m for m in f_fail), f_fail
    vm_fail.close()


# ── Case 2 (R4, R9, R12) ─────────────────────────────────────────────────────


@pytest.mark.timeout(480)
def test_case_02_persistence_across_slot_switch(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 2 (R4): every non-image/non-absent persistence.tsv row survives A -> B + control."""
    validate_persistence_table_coverage(_PERSISTENCE_TSV)

    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c2.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name="case02-persistence")
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    journal_marker = "AB3B_CASE2_SLOT_A_JOURNAL_MARKER"
    # L3: verify slot A's own /etc/machine-id matches /data/host/machine-id right after prep.
    initial_mids = json.loads(
        vm.exec(
            [
                "python3",
                "-I",
                "-B",
                "-c",
                (
                    "import json; from pathlib import Path; "
                    "print(json.dumps({'etc': Path('/etc/machine-id').read_text().strip(), "
                    "'data': Path('/data/host/machine-id').read_text().strip()}))"
                ),
            ],
            check=True,
        ).stdout.strip()
    )
    assert initial_mids["etc"] == initial_mids["data"] == slot_rehearsal.machine_id, initial_mids

    # LV5: confirm slot B's bundle root image holds an empty /etc/machine-id before install.
    slot_b_pre_mid = subprocess.run(
        ["debugfs", "-R", "cat /etc/machine-id", str(slot_rehearsal.image_b_same.root_img)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert slot_b_pre_mid == "", (
        f"slot B pre-install root must have empty machine-id: {slot_b_pre_mid!r}"
    )

    # Snapshot prep defaults before giving every persistent row a non-default value in slot A (M2).
    default_served_keys = scan_vm_ssh_host_keys(vm.vm.ssh_port)
    default_iw_out = vm.exec(["/usr/sbin/iw", "reg", "get"], check=False).stdout
    default_regdom = parse_iw_reg_country(default_iw_out)
    target_country = "GB" if default_regdom == "DE" else "DE"

    # Review 3 L1: rotate the operator `station` login key in slot A (leaving root's key intact).
    rotated_station_priv, rotated_station_pub = ensure_ssh_keypair(tmp_path / "case2-station-ssh")
    rotated_pub_line = rotated_station_pub.read_text(encoding="utf-8").strip()

    # Seed distinct non-default values in slot A for every row of persistence.tsv, including
    # freshly generated SSH host keys, a rotated station login key, and an active Wi-Fi country.
    # machine-id stays at the seeded prep id (LV5: slot A keeps its seeded /etc/machine-id).
    seed_script = (
        "set -eu\n"
        "printf 'data-a\\n' > /var/lib/silvasonic/case2-data-marker\n"
        "printf 'update-a\\n' > /data/update/case2-update-marker\n"
        "printf 'spool-a\\n' > /data/update-spool/case2-spool-marker\n"
        "cat > /etc/NetworkManager/system-connections/case2-wifi.nmconnection <<'EOF'\n"
        "[connection]\nid=case2-wifi\ntype=wifi\n[wifi]\nssid=Case2TestSSID\n"
        "[wifi-security]\nkey-mgmt=wpa-psk\npsk=case2-secret-passphrase\nEOF\n"
        "chmod 0600 /etc/NetworkManager/system-connections/case2-wifi.nmconnection\n"
        "printf 'nm-state-a\\n' > /var/lib/NetworkManager/case2-nm-marker\n"
        "printf 'rfkill-a\\n' > /var/lib/systemd/rfkill/case2-rfkill-marker\n"
        f"printf '{target_country}\\n' > /data/host/wifi-country\n"
        "systemctl restart silvasonic-wifi-country.service\n"
        "for algo in ed25519 ecdsa rsa; do\n"
        '  rm -f "/data/host/ssh/ssh_host_${algo}_key" "/data/host/ssh/ssh_host_${algo}_key.pub"\n'
        '  ssh-keygen -q -t "$algo" -N "" -C "case2" -f "/data/host/ssh/ssh_host_${algo}_key"\n'
        '  chmod 0600 "/data/host/ssh/ssh_host_${algo}_key"\n'
        '  chmod 0644 "/data/host/ssh/ssh_host_${algo}_key.pub"\n'
        "done\n"
        "systemctl restart ssh.service\n"
        f"printf '%s\\n' {shlex.quote(rotated_pub_line)} > /data/host/ssh/authorized_keys/station\n"
        "chmod 0644 /data/host/ssh/authorized_keys/station\n"
        "printf 'home-a\\n' > /home/station/case2-home-marker\n"
        "chown 1000:1000 /home/station/case2-home-marker\n"
        "printf 'silvasonic-case2\\n' > /data/host/hostname\n"
        "printf 'Europe/Berlin\\n' > /data/host/timezone\n"
        "printf 'timesync-a\\n' > /var/lib/systemd/timesync/case2-timesync-marker\n"
        "printf 'caddy-a\\n' > /var/lib/caddy/case2-caddy-marker\n"
        "printf 'identity-a\\n' > /etc/silvasonic/case2-identity-marker\n"
        f"logger -t case2 {shlex.quote(journal_marker)}\n"
        "journalctl --flush --sync\n"
        "sync\n"
    )
    vm.exec(["sh", "-c", seed_script], check=True)
    obs_a = _collect_case2_observations(
        vm,
        journal_marker=journal_marker,
        station_key_path=rotated_station_priv,
        old_station_key_path=slot_rehearsal.ssh_private_key,
    )
    # hostname is applied on boot by silvasonic-hostname.service; machine_id is read directly in A.
    obs_a["hostname"] = "silvasonic-case2"
    obs_a["expected_machine_id"] = slot_rehearsal.machine_id
    obs_a["slot_b_preinstall_machine_id"] = slot_b_pre_mid
    obs_a["ssh_default_host_keys"] = default_served_keys
    obs_a["wifi_country_default"] = default_regdom

    # Switch slots via the real switcher (A -> B).
    _install_and_activate_bundle(vm, slot_rehearsal.bundle_b_same)
    plan_trial = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_trial.partition_index, plan_trial.tryboot) == (4, True)
    st_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert st_b["confirmed_slot"] == "b"

    # Plain reboot so slot B runs a clean normal boot from [all].
    vm.exec(["systemctl", "reboot"], check=False)
    vm.wait_for_exit(timeout=90.0)
    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, False)

    obs_b = _collect_case2_observations(
        vm,
        journal_marker=journal_marker,
        pinned_host_keys=obs_a["ssh_served_host_keys"],
        station_key_path=rotated_station_priv,
        old_station_key_path=slot_rehearsal.ssh_private_key,
        work_dir=tmp_path,
    )
    assert evaluate_case2_persistence(obs_a, obs_b, persistence_path=_PERSISTENCE_TSV) == [], (
        json.dumps({"a": obs_a, "b": obs_b}, indent=2)
    )
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Control: take one bind line (/var/lib/caddy) out of slot B's /etc/fstab -> fails!
    vm.shutdown(timeout=60.0)
    mutate_root_fstab_remove_bind(disk, "root-b", "/var/lib/caddy")
    plan_ctrl = vm.start(boot_timeout=180.0, wait_systemd=False)
    assert plan_ctrl.partition_index == 4
    vm.exec(["systemctl", "is-system-running", "--wait"], timeout=120.0, check=False)
    obs_ctrl = _collect_case2_observations(
        vm,
        journal_marker=journal_marker,
        check_station_ssh=False,
        pinned_host_keys=obs_a["ssh_served_host_keys"],
        station_key_path=rotated_station_priv,
        work_dir=tmp_path,
    )
    obs_ctrl["station_ssh_login_ok"] = True
    obs_ctrl["station_sudo_ok"] = True
    obs_ctrl["old_station_key_refused"] = True
    ctrl_findings = evaluate_case2_persistence(obs_a, obs_ctrl, persistence_path=_PERSISTENCE_TSV)
    assert any("/var/lib/caddy" in m for m in ctrl_findings), ctrl_findings
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)


# ── Case 3 (R5, R9, R12) ─────────────────────────────────────────────────────


@pytest.mark.timeout(480)
def test_case_03_signed_local_update_and_schema_migration(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 3 (R5): signed update across higher schema head (steps 1-10) + no-commit control."""
    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c3.qcow2")
    vm = open_rehearsal_vm(disk, case_name="case03-update")
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    db_before = _read_db_info(vm)
    assert db_before["user_version"] == slot_rehearsal.image_a.schema_head

    # Seed three older set-aside databases owned by silvasonic so step 10 prunes the older ones.
    vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "for ts in 20260101T000001Z 20260101T000002Z 20260101T000003Z; do "
            "cp /var/lib/silvasonic/database/silvasonic.db "
            "/var/lib/silvasonic/database/silvasonic.db.rollback-$ts; "
            "chown 450:450 /var/lib/silvasonic/database/silvasonic.db.rollback-$ts; done",
        ],
        check=True,
    )

    _install_and_activate_bundle(vm, slot_rehearsal.bundle_b_schema)

    # Trial boot on slot B (steps 7-10).
    plan_trial = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_trial.partition_index, plan_trial.tryboot) == (4, True)
    st_confirmed = vm.wait_for_trial_confirmation(timeout=180.0)
    assert st_confirmed["confirmed_slot"] == "b"
    assert st_confirmed["autoboot_default_slot"] == "b"
    assert st_confirmed["pending_trial"] is None

    db_after = _read_db_info(vm)
    assert db_after["integrity"] == "ok"
    assert db_after["user_version"] == slot_rehearsal.image_b_schema.schema_head
    assert db_after["user_version"] > db_before["user_version"]

    # Older set-aside databases pruned, the newest one stays for a rollback (L6, LX5).
    remaining_sa = vm.list_set_aside_dbs()
    seeded_ts = ("20260101T000001Z", "20260101T000002Z", "20260101T000003Z")
    prune_findings = evaluate_case3_pruned_set_asides(remaining_sa, seeded_timestamps=seeded_ts)
    assert prune_findings == [], prune_findings

    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Plain reboot stays permanently on slot B.
    vm.exec(["systemctl", "reboot"], check=False)
    vm.wait_for_exit(timeout=90.0)
    plan_plain = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_plain.partition_index, plan_plain.tryboot) == (4, False)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    # Control: without the commit, the next boot is the old slot (A) with DB restored.
    disk_ctrl = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c3-ctrl-nocommit.raw", writable_raw=True
    )
    vm_ctrl = open_rehearsal_vm(disk_ctrl, case_name="case03-ctrl-nocommit")
    vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_ctrl.exec(["mkdir", "-p", "/data/update/bundles"], check=True)
    vm_ctrl.vm.copy_in(
        slot_rehearsal.bundle_b_schema, "/data/update/bundles/update.slot", durable=True
    )
    vm_ctrl.slot_cmd("install", "/data/update/bundles/update.slot", timeout=600.0, check=True)
    vm_ctrl.shutdown(timeout=60.0)

    # Replace confirm ExecStart with /bin/true so trial B never commits autoboot.txt.
    inject_root_files(
        disk_ctrl,
        "root-b",
        files={
            "/etc/systemd/system/silvasonic-slot-confirm.service.d/99-skip-commit.conf": (
                b"[Service]\nExecStart=\nExecStart=/bin/true\n"
            )
        },
    )
    vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm_ctrl.slot_cmd("activate", timeout=180.0, check=True)
    vm_ctrl.wait_for_exit(timeout=120.0)

    # Trial B boots, migrates, does NOT commit; plain reboot MUST land back on slot A.
    plan_b_nc = vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b_nc.partition_index, plan_b_nc.tryboot) == (4, True)
    assert vm_ctrl.slot_status()["autoboot_default_slot"] == "a"
    vm_ctrl.exec(["systemctl", "reboot"], check=False)
    vm_ctrl.wait_for_exit(timeout=90.0)

    plan_back_a = vm_ctrl.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_back_a.partition_index, plan_back_a.tryboot) == (3, False)
    assert _read_db_info(vm_ctrl)["user_version"] == slot_rehearsal.image_a.schema_head
    vm_ctrl.wait_for_recorder_segment_after_boot(timeout=120.0)


# ── Case 7 (R6, R9, R12) ─────────────────────────────────────────────────────


@pytest.mark.timeout(360)
def test_case_07_signature_and_tamper_refusal(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 7 (R6): unsigned, foreign, and tampered bundles refused; zero sectors outside data."""
    # Stage bad bundles + foreign cert onto an instant QCOW2 overlay, then snapshot cleanly (L3).
    before_bad = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c7-staged.qcow2")
    vm_stage = open_rehearsal_vm(before_bad, case_name="case07-stage")
    vm_stage.start(boot_timeout=180.0, wait_systemd=True)
    vm_stage.wait_for_recorder_segment_after_boot(timeout=120.0)

    vm_stage.exec(["mkdir", "-p", "/data/update/bundles"], check=True)
    vm_stage.vm.copy_in(
        slot_rehearsal.bundle_unsigned, "/data/update/bundles/unsigned.slot", durable=True
    )
    vm_stage.vm.copy_in(
        slot_rehearsal.bundle_foreign, "/data/update/bundles/foreign.slot", durable=True
    )
    vm_stage.vm.copy_in(
        slot_rehearsal.bundle_tampered, "/data/update/bundles/tampered.slot", durable=True
    )
    vm_stage.vm.copy_in(
        slot_rehearsal.foreign_cert, "/data/update/bundles/foreign-cert.pem", durable=True
    )
    vm_stage.exec(["sync"], check=True)
    vm_stage.shutdown(timeout=60.0)

    # Boot a nested QCOW2 overlay and reject all three bad bundles.
    disk = create_case_disk(before_bad, tmp_path / "c7-refusal.qcow2")
    vm = open_rehearsal_vm(disk, case_name="case07-verify")
    vm.start(boot_timeout=180.0, wait_systemd=True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    r_uns = vm.slot_cmd("install", "/data/update/bundles/unsigned.slot", json_output=True)
    assert r_uns.returncode == 4, (r_uns.stdout, r_uns.stderr)
    assert "signature_missing" in r_uns.stderr

    r_for = vm.slot_cmd("install", "/data/update/bundles/foreign.slot", json_output=True)
    assert r_for.returncode == 4, (r_for.stdout, r_for.stderr)
    assert any(tok in r_for.stderr for tok in ("certificate_untrusted", "signature_invalid"))

    r_tmp = vm.slot_cmd("install", "/data/update/bundles/tampered.slot", json_output=True)
    assert r_tmp.returncode == 4, (r_tmp.stdout, r_tmp.stderr)
    assert "image_hash_mismatch" in r_tmp.stderr

    vm.shutdown(timeout=60.0)

    # Sector-by-sector disk comparison: identical everywhere outside `data`.
    diff_refused = diff_disk_sectors(before_bad, disk)
    changed_parts = set(diff_refused.sectors_by_partition().keys())
    assert changed_parts <= {"data"}, f"unexpected disk writes outside data: {changed_parts}"

    # Control 7a: skip the slot's trusted keyring check (foreign cert) -> writes boot-b & root-b!
    vm.start(boot_timeout=180.0, wait_systemd=True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    r_ctrl = vm.slot_cmd(
        "--keyring",
        "/data/update/bundles/foreign-cert.pem",
        "install",
        "/data/update/bundles/foreign.slot",
        timeout=600.0,
    )
    assert r_ctrl.returncode == 0, (r_ctrl.stdout, r_ctrl.stderr)
    vm.shutdown(timeout=60.0)

    diff_ctrl = diff_disk_sectors(before_bad, disk)
    ctrl_parts = set(diff_ctrl.sectors_by_partition().keys())
    assert {"boot-b", "root-b"}.issubset(ctrl_parts), ctrl_parts

    # Control 7b (L1): skip pre-write image-hash check on tampered.slot -> writes boot-b!
    disk_hash_ctrl = create_case_disk(before_bad, tmp_path / "c7-hash-ctrl.qcow2")
    vm_hash = open_rehearsal_vm(disk_hash_ctrl, case_name="case07-ctrl-hash")
    vm_hash.start(boot_timeout=180.0, wait_systemd=True)
    vm_hash.wait_for_recorder_segment_after_boot(timeout=120.0)
    skip_hash_py = (
        "import sys; sys.path.insert(0, '/usr/local/libexec')\n"
        "from pathlib import Path\n"
        "import silvasonic_slot.switcher as sw_mod\n"
        "from silvasonic_slot.boot import Pi5FirmwareBootBackend\n"
        "from silvasonic_slot.confirm import build_default_confirmation_environment\n"
        "sw_mod.verify_bundle_images = lambda _bundle, _manifest: None\n"
        f"dt_str = '/proc/device-tree' if {slot_rehearsal.arch!r} == 'arm64' "
        "else '/run/silvasonic-dt'\n"
        "backend = Pi5FirmwareBootBackend(device_tree_root=Path(dt_str))\n"
        f"cfg = sw_mod.SwitcherConfig(platform={slot_rehearsal.platform!r})\n"
        "sw = sw_mod.SlotSwitcher(boot_backend=backend, config=cfg, "
        "confirm_env=build_default_confirmation_environment())\n"
        "try:\n"
        "    sw.install(Path('/data/update/bundles/tampered.slot'))\n"
        "except Exception as exc:\n"
        "    print(f'expected post-write mismatch: {exc}')\n"
    )
    vm_hash.exec(["python3", "-I", "-B", "-c", skip_hash_py], timeout=600.0, check=True)
    vm_hash.shutdown(timeout=60.0)

    diff_hash_ctrl = diff_disk_sectors(before_bad, disk_hash_ctrl)
    hash_ctrl_parts = set(diff_hash_ctrl.sectors_by_partition().keys())
    assert "boot-b" in hash_ctrl_parts, hash_ctrl_parts

    # Control 7c (L1): skip missing-signature check on unsigned.slot -> writes boot-b & root-b!
    disk_uns_ctrl = create_case_disk(before_bad, tmp_path / "c7-uns-ctrl.qcow2")
    vm_uns = open_rehearsal_vm(disk_uns_ctrl, case_name="case07-ctrl-unsigned")
    vm_uns.start(boot_timeout=180.0, wait_systemd=True)
    vm_uns.wait_for_recorder_segment_after_boot(timeout=120.0)
    skip_sig_py = (
        "import hashlib, json, sys, tarfile; sys.path.insert(0, '/usr/local/libexec')\n"
        "from pathlib import Path\n"
        "import silvasonic_slot.bundle as bundle_mod\n"
        "import silvasonic_slot.switcher as sw_mod\n"
        "from silvasonic_slot.boot import Pi5FirmwareBootBackend\n"
        "from silvasonic_slot.confirm import build_default_confirmation_environment\n"
        "def _read_unsigned(bundle_path, **_kwargs):\n"
        "    with tarfile.open(bundle_path, 'r:') as tf:\n"
        "        raw = tf.extractfile('manifest.json').read()\n"
        "    sha = hashlib.sha256(bundle_path.read_bytes()).hexdigest()\n"
        "    return bundle_mod._validate_manifest_doc(\n"
        "        json.loads(raw.decode('utf-8')), bundle_name=bundle_path.name, bundle_sha256=sha\n"
        "    )\n"
        "sw_mod.verify_and_read_bundle = _read_unsigned\n"
        f"dt_str = '/proc/device-tree' if {slot_rehearsal.arch!r} == 'arm64' "
        "else '/run/silvasonic-dt'\n"
        "backend = Pi5FirmwareBootBackend(device_tree_root=Path(dt_str))\n"
        f"cfg = sw_mod.SwitcherConfig(platform={slot_rehearsal.platform!r})\n"
        "sw = sw_mod.SlotSwitcher(boot_backend=backend, config=cfg, "
        "confirm_env=build_default_confirmation_environment())\n"
        "sw.install(Path('/data/update/bundles/unsigned.slot'))\n"
    )
    vm_uns.exec(["python3", "-I", "-B", "-c", skip_sig_py], timeout=600.0, check=True)
    vm_uns.shutdown(timeout=60.0)

    diff_uns_ctrl = diff_disk_sectors(before_bad, disk_uns_ctrl)
    uns_ctrl_parts = set(diff_uns_ctrl.sectors_by_partition().keys())
    assert {"boot-b", "root-b"}.issubset(uns_ctrl_parts), uns_ctrl_parts


# ── Case 8 (R7, R9, R11, R12) ────────────────────────────────────────────────


@pytest.mark.timeout(480)
def test_case_08_autoboot_guard_and_single_sector_commit(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 8 (R7): autoboot.txt contents, 1-sector commit diff, repair, walk, follow + control."""
    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c8.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name="case08-autoboot")

    # 1. Both contents + exact 1-sector block-level diff of one commit.
    assert read_fat_file(disk, "bootsel", "autoboot.txt") == render_autoboot_txt(3, 4)
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    _install_and_activate_bundle(vm, slot_rehearsal.bundle_b_same)
    before_commit = create_case_disk(disk, tmp_path / "c8-before-commit.raw", writable_raw=True)

    plan_trial = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_trial.partition_index, plan_trial.tryboot) == (4, True)
    st_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert st_b["confirmed_slot"] == "b"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    assert read_fat_file(disk, "bootsel", "autoboot.txt") == render_autoboot_txt(4, 3)
    commit_diff = diff_disk_sectors(before_commit, disk)
    grouped = commit_diff.sectors_by_partition()
    assert set(grouped.keys()) <= {"bootsel", "data"}, grouped
    assert len(grouped["bootsel"]) == 1, f"expected exactly 1 sector on bootsel: {grouped}"

    # 2. Missing autoboot.txt (walk lands on confirmed slot B -> guard repairs without reboot).
    write_bootsel_autoboot(disk, None)
    vm.vm.state_machine.walk_preferred_partition = 4
    plan_miss = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_miss.partition_index, plan_miss.selection_source) == (4, "partition_walk")
    assert vm.slot_status()["autoboot_state"] == "valid_b"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    assert read_fat_file(disk, "bootsel", "autoboot.txt") == render_autoboot_txt(4, 3)

    # 3. Garbage autoboot.txt -> guard repairs back to confirmed slot B.
    write_bootsel_autoboot(disk, b"X" * 64)
    vm.vm.state_machine.walk_preferred_partition = 4
    plan_garb = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_garb.partition_index, plan_garb.selection_source) == (4, "partition_walk")
    assert vm.slot_status()["autoboot_state"] == "valid_b"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    assert read_fat_file(disk, "bootsel", "autoboot.txt") == render_autoboot_txt(4, 3)

    # 4. Walk landing on the OTHER slot (A while B is confirmed) -> guard repairs & reboots once.
    write_bootsel_autoboot(disk, b"CORRUPT!" * 8)
    vm.vm.state_machine.walk_preferred_partition = 3
    plan_wrong = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_wrong.partition_index, plan_wrong.selection_source) == (3, "partition_walk")
    rec_repair = vm.wait_for_exit(timeout=180.0)
    assert rec_repair.exit_kind == "guest_reset", rec_repair

    # Even with walk_preferred_partition still 3, valid repaired autoboot.txt boots slot B!
    plan_recovered = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_recovered.partition_index, plan_recovered.selection_source) == (4, "autoboot")
    assert vm.slot_status()["confirmed_slot"] == "b"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    # 5. Valid autoboot.txt naming slot A while state names slot B -> state follows, NO reboot.
    write_bootsel_autoboot(disk, render_autoboot_txt(3, 4))
    plan_follow = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_follow.partition_index, plan_follow.selection_source) == (3, "autoboot")
    st_follow = vm.slot_status()
    assert st_follow["confirmed_slot"] == "a"
    assert vm.vm.is_running is True
    log_tail = vm.exec(["tail", "-n", "5", "/data/update/update-log.jsonl"], check=True).stdout
    assert "state_followed_autoboot" in log_tail, log_tail
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)

    # Control: guard taken out on slot B -> corrupted autoboot + walk to B stays on B unrepaired!
    inject_root_files(
        disk,
        "root-b",
        symlinks=[("/etc/systemd/system/silvasonic-slot-guard.service", "/dev/null")],
    )
    write_bootsel_autoboot(disk, b"CORRUPT!" * 8)
    vm.vm.state_machine.walk_preferred_partition = 4
    plan_ctrl = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_ctrl.partition_index, plan_ctrl.selection_source) == (4, "partition_walk")
    time.sleep(5.0)
    assert vm.vm.is_running is True
    st_ctrl = vm.slot_status()
    assert st_ctrl["booted_slot"] == "b"
    assert st_ctrl["confirmed_slot"] == "a"
    assert st_ctrl["autoboot_state"] == "garbage"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)


# ── Case 13 (R8, R9, R12, LV6, LV7, LV9, LV10, Review 3 M2) ──────────────────


@pytest.mark.timeout(480)
def test_case_13a_rollback_same_schema(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 13a (R8): same-schema rollback confirmed, then failed (Recorder fault), DB intact."""
    disk1 = create_case_disk(slot_rehearsal.base_disk, tmp_path / "c13-same.raw", writable_raw=True)
    vm1 = open_rehearsal_vm(disk1, case_name="case13a-same-schema")
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Update A -> B (same schema head) and confirm.
    _install_and_activate_bundle(vm1, slot_rehearsal.bundle_b_same)
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 4
    assert vm1.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b"
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Sentence 1a: rollback B -> A (same schema head) -> confirmed on A.
    vm1.slot_cmd("rollback", timeout=180.0, check=True)
    assert vm1.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"
    plan_rb_a = vm1.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_rb_a.partition_index, plan_rb_a.tryboot) == (3, True)
    assert vm1.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "a"
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Return to confirmed slot B (rollback A -> B) so we can test failing rollback B -> A.
    vm1.slot_cmd("rollback", timeout=180.0, check=True)
    assert vm1.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"
    assert vm1.start(boot_timeout=180.0, wait_systemd=True).partition_index == 4
    assert vm1.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b"
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm1.shutdown(timeout=60.0)

    # Sentence 1b (Review 3 M2, LV10): fault slot A's Recorder (120 s Check 1) rather than migrate
    # so migrate + station services start normally while Check 1 triggers fallback without waiting
    # for the 600 s deadline.
    inject_root_files(
        disk1,
        "root-a",
        files={
            "/etc/systemd/system/silvasonic-recorder@.service.d/99-fail.conf": (
                b"[Service]\nRestart=no\nExecStart=\nExecStart=/bin/false\n"
            )
        },
    )
    vm1.start(boot_timeout=180.0, wait_systemd=True)
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)
    _write_rollback_marker(vm1)
    db_before = _read_db_info(vm1)
    assert db_before["integrity"] == "ok" and db_before["rollback_marker"] is not None
    names_before = _database_dir_names(vm1)
    vm1.slot_cmd("rollback", timeout=180.0, check=True)
    assert vm1.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"

    plan_fail_a = vm1.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_fail_a.partition_index, plan_fail_a.tryboot) == (3, True)
    rec_fb = vm1.wait_for_exit(timeout=240.0)
    assert rec_fb.exit_kind == "guest_reset", rec_fb

    # Newer slot B boots again cleanly and records.
    plan_back_b = vm1.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_back_b.partition_index, plan_back_b.tryboot) == (4, False)
    assert vm1.slot_status()["confirmed_slot"] == "b"

    # Its database is the one it had: the marked row is there and nothing was restored or set aside.
    # Not byte for byte: the other services of the trial slot write to it as usual.
    assert _read_db_info(vm1) == db_before
    assert _database_dir_names(vm1) == names_before
    vm1.wait_for_recorder_segment_after_boot(timeout=120.0)


@pytest.mark.timeout(480)
def test_case_13b_rollback_schema_guard_and_control(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """Case 13b (R8): lower-schema & legacy rollback refusals plus refusal-bypassed control."""
    disk2 = create_case_disk(
        slot_rehearsal.base_disk, tmp_path / "c13-schema.raw", writable_raw=True
    )
    vm2 = open_rehearsal_vm(disk2, case_name="case13b-schema-refusal")
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)

    _install_and_activate_bundle(vm2, slot_rehearsal.bundle_b_schema)
    assert vm2.start(boot_timeout=180.0, wait_systemd=True).partition_index == 4
    assert vm2.wait_for_trial_confirmation(timeout=180.0)["confirmed_slot"] == "b"
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Sentence 2a: rollback to lower schema head refused, state & autoboot unchanged.
    state_before = vm2.exec(["cat", "/data/update/state.json"], check=True).stdout
    r_low = vm2.slot_cmd("rollback", json_output=True)
    assert r_low.returncode == 3, (r_low.stdout, r_low.stderr)
    assert "rollback_schema_head_below_db" in r_low.stderr
    assert vm2.exec(["cat", "/data/update/state.json"], check=True).stdout == state_before
    assert vm2.slot_status()["autoboot_default_slot"] == "b"

    # Sentence 2b: rollback to legacy slot A refused, state & autoboot unchanged.
    vm2.exec(
        [
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import json; from pathlib import Path\n"
                "p = Path('/data/update/state.json')\n"
                "d = json.loads(p.read_text()); d['slots']['a']['kind'] = 'legacy'\n"
                "p.write_text(json.dumps(d, indent=2) + '\\n')\n"
            ),
        ],
        check=True,
    )
    state_legacy = vm2.exec(["cat", "/data/update/state.json"], check=True).stdout
    r_leg = vm2.slot_cmd("rollback", json_output=True)
    assert r_leg.returncode == 3, (r_leg.stdout, r_leg.stderr)
    assert "rollback_legacy_slot" in r_leg.stderr
    assert vm2.exec(["cat", "/data/update/state.json"], check=True).stdout == state_legacy
    # Restore slot A kind='image' for the control.
    vm2.exec(
        [
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import sys; from pathlib import Path; "
                "Path('/data/update/state.json').write_text(sys.stdin.read(), encoding='utf-8')"
            ),
        ],
        input_text=state_before,
        check=True,
    )

    # Control: refusal taken out, marked row written before rollback, fault slot A's Recorder
    # (120 s Check 1, LV7/LV10) -> slot A's recover unit restores the pre-migration backup,
    # Check 1 fails, slot B boots and migrates the restored backup forward -> marked row is GONE!
    _write_rollback_marker(vm2)
    assert _read_db_info(vm2)["rollback_marker"] is not None
    vm2.shutdown(timeout=60.0)

    # Fault slot A's Recorder (runs Check 1 120 s fallback after recover restores the DB, LV10).
    inject_root_files(
        disk2,
        "root-a",
        files={
            "/etc/systemd/system/silvasonic-recorder@.service.d/99-fail.conf": (
                b"[Service]\nRestart=no\nExecStart=\nExecStart=/bin/false\n"
            )
        },
    )
    vm2.start(boot_timeout=180.0, wait_systemd=True)
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Bypass only the schema-head refusal by invoking _arm_trial directly inside slot B.
    bypass_py = (
        "import sys; sys.path.insert(0, '/usr/local/libexec')\n"
        "from pathlib import Path\n"
        "from silvasonic_slot.boot import Pi5FirmwareBootBackend\n"
        "from silvasonic_slot.confirm import build_default_confirmation_environment\n"
        "from silvasonic_slot.state import read_state\n"
        "from silvasonic_slot.switcher import SlotSwitcher, SwitcherConfig\n"
        f"dt_str = '/proc/device-tree' if {slot_rehearsal.arch!r} == 'arm64' "
        "else '/run/silvasonic-dt'\n"
        "dt = Path(dt_str)\n"
        "backend = Pi5FirmwareBootBackend(device_tree_root=dt)\n"
        f"cfg = SwitcherConfig(platform={slot_rehearsal.platform!r})\n"
        "sw = SlotSwitcher(boot_backend=backend, config=cfg, "
        "confirm_env=build_default_confirmation_environment())\n"
        "st = read_state(cfg.state_path)\n"
        "assert st is not None\n"
        "sw._arm_trial(running_slot='b', target_slot='a', state=st, trial_kind='rollback')\n"
    )
    vm2.exec(["python3", "-I", "-B", "-c", bypass_py], timeout=60.0, check=False)
    assert vm2.wait_for_exit(timeout=120.0).exit_kind == "guest_reset"

    # Trial A boots, restores pre-migration DB, fails Check 1 (Recorder, 120 s), reboots to B.
    plan_ctrl_a = vm2.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_ctrl_a.partition_index, plan_ctrl_a.tryboot) == (3, True)
    assert vm2.wait_for_exit(timeout=240.0).exit_kind == "guest_reset"

    # Slot B boots, migrates the restored pre-migration DB forward -> marked row is GONE!
    plan_ctrl_b = vm2.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_ctrl_b.partition_index, plan_ctrl_b.tryboot) == (4, False)
    db_after_ctrl = _read_db_info(vm2)
    assert db_after_ctrl["user_version"] == slot_rehearsal.image_b_schema.schema_head
    assert db_after_ctrl["rollback_marker"] is None, (
        f"control expected marked row to vanish without refusal, got {db_after_ctrl}"
    )
    vm2.wait_for_recorder_segment_after_boot(timeout=120.0)


@pytest.mark.timeout(480)
def test_case_p4_shared_identity_and_delayed_etc_bind(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """ADR-0056 P4 (VM, slot): shared /data/identity across slots + delayed /etc/silvasonic bind.

    Proves:
    1. Identity written via ``install.py`` into ``/data/identity`` (bound at
       ``/etc/silvasonic``) lets Slot A and Slot B sign in with the same Gateway
       login and report the exact same ``station-id``.
    2. When the ``/etc/silvasonic`` bind mount is delayed by 5 s at boot, Caddy, API,
       Controller, Processor, Fleet-Agent, and Network-Helper wait for
       ``RequiresMountsFor=/etc/silvasonic`` and then come up with their login, write
       switch, encryption key, fleet token, and marker. The Recorder waits as well: every
       bind is ordered before ``local-fs.target`` (ADR-0044 §5.3).
    3. When the bind fails, the Recorder records all the same (rule 3), and no unit that
       reads the identity starts on the slot's empty directory.
    """
    disk = create_case_disk(slot_rehearsal.base_disk, tmp_path / "p4-slot.raw", writable_raw=True)
    vm = open_rehearsal_vm(disk, case_name="case-p4-identity-bind")
    plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    gw_user = "slot-op"
    gw_pw = "SlotSharedGatewayPass-42!"
    fleet_tok = "sft_SlotSharedFleetToken12345678"

    # Provision identity via install.py onto the shared /etc/silvasonic (/data/identity) bind.
    vm.exec(
        ["python3", "-I", "/opt/silvasonic/current/deploy/native/install.py", "init-identity"],
        check=True,
    )
    vm.exec(
        [
            "python3",
            "-I",
            "/opt/silvasonic/current/deploy/native/install.py",
            "set-gateway-login",
            "--user",
            gw_user,
            "--password-stdin",
        ],
        input_text=f"{gw_pw}\n",
        check=True,
    )
    vm.exec(
        [
            "python3",
            "-I",
            "/opt/silvasonic/current/deploy/native/install.py",
            "set-fleet",
            "--url",
            "http://127.0.0.1:9999",
            "--allow-http",
            "--token-stdin",
        ],
        input_text=f"{fleet_tok}\n",
        check=True,
    )
    vm.exec(
        [
            "python3",
            "-I",
            "/opt/silvasonic/current/deploy/native/install.py",
            "set-network-helper",
            "on",
        ],
        check=True,
    )
    vm.exec(
        [
            "sh",
            "-eu",
            "-c",
            "printf 'SILVASONIC_API_WRITES_ENABLED=true\\n' > /etc/silvasonic/station.env && "
            "chown root:silvasonic /etc/silvasonic/station.env && "
            "chmod 0640 /etc/silvasonic/station.env",
        ],
        check=True,
    )
    station_id_a = vm.exec(["cat", "/etc/silvasonic/station-id"], check=True).stdout.strip()
    assert station_id_a

    def _probe_gateway_json(path: str) -> dict[str, Any]:
        py = (
            "import base64, json, sys, urllib.request\n"
            "cfg = json.loads(sys.stdin.read())\n"
            "req = urllib.request.Request('http://127.0.0.1:80' + cfg['path'])\n"
            "raw = f\"{cfg['user']}:{cfg['password']}\".encode('utf-8')\n"
            "req.add_header('Authorization', 'Basic ' + base64.b64encode(raw).decode('ascii'))\n"
            "with urllib.request.urlopen(req, timeout=10) as resp:\n"
            "    print(resp.read().decode('utf-8'))\n"
        )
        out = vm.exec(
            ["python3", "-I", "-B", "-c", py],
            input_text=json.dumps({"user": gw_user, "password": gw_pw, "path": path}),
            check=True,
        ).stdout.strip()
        parsed: dict[str, Any] = json.loads(out)
        return parsed

    vm.exec(["systemctl", "restart", "silvasonic.target", "caddy.service"], check=True)
    info_a = _probe_gateway_json("/api/v1/info")
    assert info_a.get("writes_enabled") is True, info_a
    station_a = _probe_gateway_json("/api/v1/station")
    assert station_a.get("id") == station_id_a, station_a

    # Install same-schema Slot B bundle; guest arms tryboot and resets into Slot B.
    _install_and_activate_bundle(vm, slot_rehearsal.bundle_b_same)

    # Inject a 5 s delay before /etc/silvasonic mounts on Slot B after root-b is written.
    inject_root_files(
        disk,
        "root-b",
        files={
            "/etc/systemd/system/p4-delay-etc-silvasonic.service": (
                b"[Unit]\n"
                b"Description=P4 test delay before /etc/silvasonic bind mount\n"
                b"DefaultDependencies=no\n"
                b"Before=etc-silvasonic.mount\n"
                b"After=data.mount\n\n"
                b"[Service]\n"
                b"Type=oneshot\n"
                b"ExecStart=/bin/sleep 5\n"
            ),
            "/etc/systemd/system/etc-silvasonic.mount.d/99-order-delay.conf": (
                b"[Unit]\n"
                b"Requires=p4-delay-etc-silvasonic.service\n"
                b"After=p4-delay-etc-silvasonic.service\n"
            ),
        },
    )

    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Same Gateway login and same station-id reported by the API on Slot B; every unit is active.
    assert vm.exec(["cat", "/etc/silvasonic/station-id"], check=True).stdout.strip() == station_id_a
    info_b = _probe_gateway_json("/api/v1/info")
    assert info_b.get("writes_enabled") is True, info_b
    station_b = _probe_gateway_json("/api/v1/station")
    assert station_b.get("id") == station_id_a, station_b

    for unit in (
        "caddy.service",
        "silvasonic-api.service",
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-fleet-agent.service",
        "silvasonic-network-helper.service",
    ):
        state = vm.exec(["systemctl", "is-active", unit], check=True).stdout.strip()
        assert state == "active", f"{unit} not active after delayed /etc/silvasonic bind: {state}"

    # The delay is real, and nothing that reads the identity started before the bind.
    timing_py = (
        "import json, subprocess\n"
        "def ts(unit, prop):\n"
        "    cmd = ['systemctl', 'show', unit, '-p', prop, '--value']\n"
        "    out = subprocess.check_output(cmd, text=True).strip()\n"
        "    return int(out) if out.isdigit() else 0\n"
        "rec_cmd = [\n"
        "    'systemctl', 'list-units', '--type=service', '--state=active',\n"
        "    '--no-legend', '--plain', 'silvasonic-recorder@*.service',\n"
        "]\n"
        "rec_units = subprocess.check_output(rec_cmd, text=True).splitlines()\n"
        "rec = rec_units[0].split()[0]\n"
        "print(json.dumps({\n"
        "    'recorder_start': ts(rec, 'ExecMainStartTimestampMonotonic'),\n"
        "    'etc_mount_done': ts('etc-silvasonic.mount', 'ActiveEnterTimestampMonotonic'),\n"
        "    'api_start': ts('silvasonic-api.service', 'ExecMainStartTimestampMonotonic'),\n"
        "}))\n"
    )
    timings = json.loads(vm.exec(["python3", "-I", "-B", "-c", timing_py], check=True).stdout)
    assert timings["etc_mount_done"] > 0 and timings["recorder_start"] > 0, timings
    assert timings["api_start"] >= timings["etc_mount_done"], timings

    # The bind fails: the Recorder records without it (ADR-0056 rule 3). Both roots carry the
    # fault, so it holds whether or not the trial of Slot B was confirmed.
    vm.shutdown()
    for root in ("root-a", "root-b"):
        inject_root_files(
            disk,
            root,
            files={
                "/etc/systemd/system/p4-delay-etc-silvasonic.service": (
                    b"[Unit]\n"
                    b"Description=P4 test failure before /etc/silvasonic bind mount\n"
                    b"DefaultDependencies=no\n"
                    b"Before=etc-silvasonic.mount\n"
                    b"After=data.mount\n\n"
                    b"[Service]\n"
                    b"Type=oneshot\n"
                    b"ExecStart=/bin/false\n"
                ),
                "/etc/systemd/system/etc-silvasonic.mount.d/99-order-delay.conf": (
                    b"[Unit]\n"
                    b"Requires=p4-delay-etc-silvasonic.service\n"
                    b"After=p4-delay-etc-silvasonic.service\n"
                ),
            },
        )
    vm.start(boot_timeout=180.0, wait_systemd=True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    for unit in (
        "etc-silvasonic.mount",
        "caddy.service",
        "silvasonic-api.service",
        "silvasonic-controller.service",
        "silvasonic-processor.service",
        "silvasonic-fleet-agent.service",
        "silvasonic-network-helper.service",
    ):
        state = vm.exec(["systemctl", "is-active", unit], check=False).stdout.strip()
        assert state in ("inactive", "failed"), f"{unit} is {state} without the identity bind"
