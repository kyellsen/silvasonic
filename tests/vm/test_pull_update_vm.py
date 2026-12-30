"""VM rehearsal cases for autonomous pull updates (ADR-0044 §6, package up2 R13).

Exercises the two-half pull-update client (``silvasonic-update-fetch.service``
running unprivileged as UID/GID 454 and ``silvasonic-update-apply.service``
running as root with ``PrivateNetwork=yes``) against a real static HTTP tree
published by ``scripts/update_channel.py`` on the Pi 5 firmware stand-in VM rig:

- **Happy path:** Boots slot A, pulls a signed ``update_channel.py`` channel
  envelope and slot bundle over an SSH-forwarded loopback HTTP server, verifies
  that Fetch spools the bundle under ``/data/update-spool`` as
  ``silvasonic-update-fetch``, runs Apply to install and arm slot B inside the
  configured window, boots the slot-B trial, confirms and commits
  ``autoboot.txt``, and verifies ``/run/silvasonic-update/status.json``.
- **Fallback and single-attempt refusal:** Publishes a signed bundle whose
  ``silvasonic-recorder@.service`` is masked, lets Fetch and Apply install and
  arm slot B, verifies slot B fails local confirmation and falls back to slot A,
  and proves that a subsequent Fetch + Apply cycle records the release as failed
  and refuses to re-arm it.

Requires KVM and prepared slot rehearsal images (``just build-vm-slots``).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    VmError,
    build_ssh_cmd,
    inject_root_files,
    read_partition_table,
)
from silvasonic.test_utils.station_vm.slot_rehearsal import (
    DEFAULT_SLOT_DISK_LAYOUT,
    assemble_ab_slot_disk,
    build_data_partition_image,
    standin_models_files,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

_GUEST_LOOPBACK_PORT = 18443
_VM_STATION_ID = "01960000-0000-7000-8000-000000000101"
# Debian's initramfs mounts /run noexec: a shim there is skipped without a word.
_NTP_SHIM_DIR = "/dev/shm/vm-ntp-shim"
_UPDATE_SERVICE_UNITS = ("silvasonic-update-fetch.service", "silvasonic-update-apply.service")


class _StaticRangeServer:
    """Host-side loopback HTTP server with ``Range`` support serving an update tree."""

    def __init__(self, tree_dir: Path) -> None:
        self.tree_dir = tree_dir.resolve()
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> _StaticRangeServer:
        tree_root = self.tree_dir

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                rel = self.path.split("?", 1)[0].lstrip("/")
                target = (tree_root / rel).resolve()
                if not target.is_relative_to(tree_root) or not target.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                size = target.stat().st_size
                rng = self.headers.get("Range")
                start = 0
                end = size - 1
                status = 200
                if rng and rng.startswith("bytes="):
                    spec = rng.removeprefix("bytes=")
                    s_part, e_part = spec.split("-", 1)
                    start = int(s_part) if s_part else 0
                    end = int(e_part) if e_part else size - 1
                    if start >= size or end < start:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    status = 206

                length = end - start + 1
                self.send_response(status)
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)

        class _TCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._server = _TCPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


class _GuestReverseTunnel:
    """Expose host ``127.0.0.1:host_port`` inside the offline VM on ``127.0.0.1:guest_port``."""

    def __init__(self, vm: SlotRehearsalVm, *, guest_port: int, host_port: int) -> None:
        self._vm = vm
        self._guest_port = guest_port
        self._host_port = host_port
        self._proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> _GuestReverseTunnel:
        base = build_ssh_cmd(
            port=self._vm.vm.ssh_port,
            key_path=self._vm.vm.ssh_key,
            remote_cmd=[],
        )
        # Insert reverse-forward flags before destination argument.
        ssh_argv = [
            *base[:-1],
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-R",
            f"127.0.0.1:{self._guest_port}:127.0.0.1:{self._host_port}",
            base[-1],
        ]
        self._proc = subprocess.Popen(
            ssh_argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Wait briefly for the listener inside the guest to bind.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                stderr = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"SSH reverse tunnel exited early: {stderr}")
            probe = self._vm.exec(
                [
                    "python3",
                    "-c",
                    (
                        "import socket; s=socket.create_connection("
                        f"('127.0.0.1', {self._guest_port}), timeout=1); s.close()"
                    ),
                ],
                check=False,
            )
            if probe.returncode == 0:
                return self
            time.sleep(0.25)
        raise RuntimeError(f"timed out waiting for reverse tunnel on guest :{self._guest_port}")

    def __exit__(self, *_exc: object) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5.0)


def _render_update_vm_dropin(*, arch: str, platform: str) -> bytes:
    """Render ``90-vm.conf`` pointing update units at the VM DT shim and offline NTP shim."""
    env_items = [
        f"SILVASONIC_SLOT_PLATFORM={platform}",
        f"PATH={_NTP_SHIM_DIR}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ]
    if arch != "arm64":
        env_items.insert(0, "SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt")
    lines = ["[Service]", *(f"Environment={item}" for item in env_items)]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _install_guest_ntp_shim(vm: SlotRehearsalVm) -> None:
    """Install a volatile ``timedatectl`` shim so the offline VM simulates a synced clock."""
    shim = (
        "#!/bin/sh\n"
        'if [ "$1" = "show" ] && [ "$2" = "-p" ] && [ "$3" = "NTPSynchronized" ]; then\n'
        "  echo yes\n"
        "  exit 0\n"
        "fi\n"
        'exec /usr/bin/timedatectl "$@"\n'
    )
    vm.exec(
        [
            "sh",
            "-c",
            f"mkdir -p {_NTP_SHIM_DIR} && cat > {_NTP_SHIM_DIR}/timedatectl <<'EOF'\n"
            f"{shim}EOF\nchmod 0755 {_NTP_SHIM_DIR}/timedatectl",
        ],
        check=True,
    )
    probe = vm.exec(
        [f"{_NTP_SHIM_DIR}/timedatectl", "show", "-p", "NTPSynchronized", "--value"], check=True
    )
    assert probe.stdout.strip() == "yes", probe


def _guest_update_report(vm: SlotRehearsalVm) -> str:
    """Return what the update units reported, for the message of a failed assertion."""
    return vm.exec(
        [
            "sh",
            "-c",
            "cat /data/update-spool/fetch-state.json /run/silvasonic-update/status.json; "
            "journalctl --no-pager -o short-monotonic -u 'silvasonic-update*' "
            "-u 'silvasonic-slot*' -n 80",
        ],
        check=False,
    ).stdout


def _fetch_and_arm_trial(vm: SlotRehearsalVm, *, outside_window: bool = False) -> None:
    """Run Fetch, then Apply, and wait for the reboot into the slot-B trial.

    Outside the window Apply must install and wait; only ``apply --now`` then arms the trial.
    """
    vm.exec(["systemctl", "start", "silvasonic-update-fetch.service"], check=True, timeout=600.0)
    fetched = json.loads(vm.exec(["cat", "/data/update-spool/fetch-state.json"], check=True).stdout)
    assert fetched["bundle_ready"] and fetched["models_ready"], _guest_update_report(vm)
    if outside_window:
        vm.exec(
            ["systemctl", "start", "silvasonic-update-apply.service"], check=True, timeout=600.0
        )
        waiting = json.loads(
            vm.exec(["cat", "/run/silvasonic-update/status.json"], check=True).stdout
        )
        assert (waiting["phase"], waiting["reason"]) == (
            "installed_waiting_for_window",
            "outside_window",
        ), _guest_update_report(vm)
        vm.exec(["systemd-run", "--collect", "silvasonic-update", "apply", "--now"], check=True)
    else:
        vm.exec(["systemctl", "start", "--no-block", "silvasonic-update-apply.service"])
    try:
        record = vm.wait_for_exit(timeout=360.0)
    except VmError as exc:
        raise AssertionError(f"no reboot into the trial: {_guest_update_report(vm)}") from exc
    assert record.exit_kind == "guest_reset", record


def _install_guest_update_dropins(vm: SlotRehearsalVm, *, arch: str, platform: str) -> None:
    """Point the update units of a freshly pulled slot at the VM shims through ``/run``."""
    text = _render_update_vm_dropin(arch=arch, platform=platform).decode()
    script = "".join(
        f"mkdir -p /run/systemd/system/{unit}.d && "
        f"cat > /run/systemd/system/{unit}.d/90-vm.conf <<'EOF'\n{text}EOF\n"
        for unit in _UPDATE_SERVICE_UNITS
    )
    vm.exec(["sh", "-c", f"set -e\n{script}systemctl daemon-reload"], check=True)


def _write_model_cache(cache_dir: Path) -> Path:
    """Lay out the stand-in models of the rehearsal bundles as ``publish --model-cache`` wants."""
    for rel, payload in standin_models_files().items():
        target = cache_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        (target.parent / "LICENSE.txt").write_text("MIT (stand-in model)\n", encoding="utf-8")
    return cache_dir


def _closed_window_after(now_utc: dt.datetime) -> str:
    """Return a 2-hour UTC window that opens only six hours after ``now_utc``."""
    start = (now_utc + dt.timedelta(hours=6)).strftime("%H:%M")
    end = (now_utc + dt.timedelta(hours=8)).strftime("%H:%M")
    return f"{start}-{end}"


def _open_window_around(now_utc: dt.datetime) -> str:
    """Return a 4-hour UTC window ``HH:MM-HH:MM`` enclosing ``now_utc`` with > 2 h left."""
    start = (now_utc - dt.timedelta(hours=1)).strftime("%H:%M")
    end = (now_utc + dt.timedelta(hours=3)).strftime("%H:%M")
    return f"{start}-{end}"


def _prepare_pull_vm_disk(
    slot_rehearsal: PreparedSlotRehearsal,
    work_dir: Path,
    *,
    disk_name: str,
    window: str,
) -> Path:
    """Create a writable case disk with VM update drop-ins and loopback ``update.env``."""
    work_dir.mkdir(parents=True, exist_ok=True)
    # The client keeps 3 GiB of ``data`` free, which is all the rig's default disk has.
    layout = dataclasses.replace(DEFAULT_SLOT_DISK_LAYOUT, data_mib=8192)
    data_img = build_data_partition_image(
        work_dir / f"{disk_name}.data.img",
        size_mib=layout.data_mib,
        persistence_path=_REPO_ROOT / "deploy" / "image" / "persistence.tsv",
        ssh_login_pub=slot_rehearsal.ssh_public_key,
        host_keys_dir=slot_rehearsal.host_keys_dir,
        slot_a_meta=slot_rehearsal.image_a,
        machine_id=slot_rehearsal.machine_id,
        hostname=slot_rehearsal.hostname,
        models_files=standin_models_files(),
    )
    disk = assemble_ab_slot_disk(
        work_dir / f"{disk_name}.raw",
        boot_a_img=slot_rehearsal.image_a.boot_img,
        root_a_img=slot_rehearsal.image_a.root_img,
        data_img=data_img,
        layout=layout,
    )

    dropin = _render_update_vm_dropin(arch=slot_rehearsal.arch, platform=slot_rehearsal.platform)
    # Slot B is empty until the pull installs it: its drop-ins go into /run after its boot.
    inject_root_files(
        disk,
        "root-a",
        files={
            f"/etc/systemd/system/{unit}.d/90-vm.conf": dropin for unit in _UPDATE_SERVICE_UNITS
        },
    )

    update_env = (
        f"SILVASONIC_UPDATE_URL=http://127.0.0.1:{_GUEST_LOOPBACK_PORT}\n"
        "SILVASONIC_UPDATE_CHANNEL=stable\n"
        "SILVASONIC_UPDATE_GROUP=default\n"
        "SILVASONIC_UPDATE_MODE=auto\n"
        f"SILVASONIC_UPDATE_WINDOW={window}\n"
        "SILVASONIC_UPDATE_TIMEZONE=UTC\n"
        # The default of 4 MiB/s stretches the 550 MB download to more than two minutes.
        "SILVASONIC_UPDATE_RATE_LIMIT_KIB=65536\n"
    ).encode()
    inject_root_files(
        disk,
        "data",
        files={
            "/identity/update.env": update_env,
            "/identity/station-id": f"{_VM_STATION_ID}\n".encode(),
        },
        modes={
            "/identity/update.env": 0o644,
            "/identity/station-id": 0o644,
        },
    )
    return disk


def _build_broken_recorder_bundle(
    slot_rehearsal: PreparedSlotRehearsal,
    work_dir: Path,
    *,
    release: str,
) -> Path:
    """Build a signed slot bundle whose ``silvasonic-recorder@.service`` is masked."""
    import build_slot_bundle

    work_dir.mkdir(parents=True, exist_ok=True)
    broken_root = work_dir / "root-broken.img"
    shutil.copyfile(slot_rehearsal.image_b_same.root_img, broken_root)
    subprocess.run(
        [
            "debugfs",
            "-w",
            "-R",
            "rm /etc/systemd/system/silvasonic-recorder@.service",
            str(broken_root),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "debugfs",
            "-w",
            "-R",
            "symlink /etc/systemd/system/silvasonic-recorder@.service /dev/null",
            str(broken_root),
        ],
        check=True,
        capture_output=True,
    )
    out = work_dir / f"silvasonic-{release}-{slot_rehearsal.platform}.slot.tar"
    build_slot_bundle.build_slot_bundle(
        boot_image=slot_rehearsal.image_b_same.boot_img,
        root_image=broken_root,
        release=release,
        platform=slot_rehearsal.platform,
        schema_head=slot_rehearsal.image_b_same.schema_head,
        key_path=slot_rehearsal.signing_key,
        cert_path=slot_rehearsal.signing_cert,
        output_path=out,
    )
    return out


@pytest.mark.timeout(900)
def test_pull_update_happy_path_commits_slot_b(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """R13 (happy path): pull from update_channel.py tree -> trial slot B -> commit."""
    import update_channel

    now_utc = dt.datetime.now(dt.UTC)
    tree = tmp_path / "update-tree"
    tree.mkdir()
    update_channel.publish_bundle(
        tree=tree,
        bundle_path=slot_rehearsal.bundle_b_same,
        channel="stable",
        percent=100,
        model_cache=_write_model_cache(tmp_path / "model-cache"),
        key_path=slot_rehearsal.signing_key,
        cert_path=slot_rehearsal.signing_cert,
        keyring_path=slot_rehearsal.signing_cert,
        now_utc=now_utc,
    )

    disk = _prepare_pull_vm_disk(
        slot_rehearsal,
        tmp_path / "happy-disk",
        disk_name="pull-happy",
        window=_open_window_around(now_utc),
    )
    # H1: simulate a station upgraded from a pre-up2 release that had no /data/update-spool;
    # booting slot A must recreate it via /etc/tmpfiles.d/silvasonic-update.conf as 454:454 0750.
    data_part = read_partition_table(disk).find_partition("data")
    subprocess.run(
        ["debugfs", "-w", "-R", "rmdir /update-spool", f"{disk}?offset={data_part.start_bytes}"],
        check=True,
        capture_output=True,
    )
    vm = open_rehearsal_vm(disk, case_name="case-up2-pull-happy")

    with _StaticRangeServer(tree) as srv:
        plan_a = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        _install_guest_ntp_shim(vm)

        with _GuestReverseTunnel(vm, guest_port=_GUEST_LOOPBACK_PORT, host_port=srv.port):
            # The spool must exist and belong to the fixed account 454, mode 0750.
            spool_stat = vm.exec(
                ["stat", "-c", "%u:%g %a", "/data/update-spool"],
                check=True,
            ).stdout.strip()
            assert spool_stat == "454:454 750", spool_stat

            # Apply has PrivateNetwork=yes and still installs + arms trial from spool!
            _fetch_and_arm_trial(vm)

    # Boot into one-shot slot-B trial and verify confirmation + commit.
    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
    status_b = vm.wait_for_trial_confirmation(timeout=180.0)
    assert status_b["confirmed_slot"] == "b"
    assert status_b["autoboot_default_slot"] == "b"
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)

    # Confirm status.json schema and CLI output on the updated slot.
    _install_guest_ntp_shim(vm)
    _install_guest_update_dropins(vm, arch=slot_rehearsal.arch, platform=slot_rehearsal.platform)
    vm.exec(["systemctl", "start", "silvasonic-update-apply.service"], check=True)
    upd_status = json.loads(
        vm.exec(["cat", "/run/silvasonic-update/status.json"], check=True).stdout
    )
    assert upd_status["schema_version"] == 1
    assert upd_status["running_release"] == slot_rehearsal.image_b_same.release
    vm.shutdown(timeout=60.0)


@pytest.mark.timeout(900)
def test_pull_update_failed_trial_falls_back_and_is_not_retried(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """R13 (fallback): ``apply --now`` arms a broken release; it falls back and stays refused."""
    import update_channel

    now_utc = dt.datetime.now(dt.UTC)
    broken_release = "99.0.0+deadbeef"
    broken_bundle = _build_broken_recorder_bundle(
        slot_rehearsal,
        tmp_path / "broken-bundle",
        release=broken_release,
    )
    tree = tmp_path / "broken-tree"
    tree.mkdir()
    update_channel.publish_bundle(
        tree=tree,
        bundle_path=broken_bundle,
        channel="stable",
        percent=100,
        key_path=slot_rehearsal.signing_key,
        cert_path=slot_rehearsal.signing_cert,
        keyring_path=slot_rehearsal.signing_cert,
        now_utc=now_utc,
    )

    disk = _prepare_pull_vm_disk(
        slot_rehearsal,
        tmp_path / "fallback-disk",
        disk_name="pull-fallback",
        window=_closed_window_after(now_utc),
    )
    vm = open_rehearsal_vm(disk, case_name="case-up2-pull-fallback")

    with _StaticRangeServer(tree) as srv:
        # 1. Boot slot A, pull broken bundle, and arm slot-B trial.
        plan_a1 = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_a1.partition_index, plan_a1.tryboot) == (3, False)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        _install_guest_ntp_shim(vm)

        with _GuestReverseTunnel(vm, guest_port=_GUEST_LOOPBACK_PORT, host_port=srv.port):
            _fetch_and_arm_trial(vm, outside_window=True)

        # 2. Boot slot-B trial: masked Recorder fails Check 1 -> reboot back to slot A.
        plan_b = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
        assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
        rec_b = vm.wait_for_exit(timeout=300.0)
        assert rec_b.exit_kind == "guest_reset", rec_b

        # 3. Back on slot A: guard logs fallback; next Fetch+Apply refuses to re-arm.
        plan_a2 = vm.start(boot_timeout=180.0, wait_systemd=True)
        assert (plan_a2.partition_index, plan_a2.tryboot) == (3, False)
        vm.wait_for_recorder_segment_after_boot(timeout=120.0)
        _install_guest_ntp_shim(vm)

        with _GuestReverseTunnel(vm, guest_port=_GUEST_LOOPBACK_PORT, host_port=srv.port):
            vm.exec(["systemctl", "start", "silvasonic-update-fetch.service"], check=True)
            vm.exec(["systemctl", "start", "silvasonic-update-apply.service"], check=True)

        upd_status = json.loads(
            vm.exec(["cat", "/run/silvasonic-update/status.json"], check=True).stdout
        )
        assert upd_status["phase"] == "failed", upd_status
        assert upd_status["reason"] == "release_failed_previously", upd_status

        slot_st = vm.slot_status()
        assert slot_st["booted_slot"] == "a"
        assert slot_st["autoboot_default_slot"] == "a"
        assert slot_st["pending_trial"] is None
        vm.shutdown(timeout=60.0)
