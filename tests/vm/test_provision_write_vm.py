"""VM rehearsal case for ``provision.py write`` (ADR-0057 §2.10, R11).

Writes a blank 64 GB sparse disk image through the real ``deploy/provision``
writer using the rehearsal slot bundle, injects only the VM guest harness
drop-in needed by the x86_64/arm64 QEMU rig, boots the written disk in
``SlotRehearsalVm``, and proves that the freshly written medium passes its first
boot on slot A, confirms slot B in one trial (ADR-0057 §2.6), records audio
segments, and lets the operator of the batch file in.

Requires KVM and prepared slot rehearsal images (``just build-vm-slots``).
Not executed inside the headless unit-test sandbox.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_box.bundle import create_standin_models_cache
from silvasonic.test_utils.station_vm import (
    PreparedSlotRehearsal,
    SlotRehearsalVm,
    inject_root_files,
    read_ext4_file_optional,
)

pytestmark = pytest.mark.vm

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROVISION_DIR = _REPO_ROOT / "deploy" / "provision"
_LAYOUT_DIR = _REPO_ROOT / "deploy" / "layout"
for _p in (_PROVISION_DIR, _LAYOUT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

#: Valid bcrypt hash for an invented VM test login (not a real credential).
_VM_TEST_BCRYPT_HASH = "$2b$12$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234"


def _render_first_boot_vm_dropin(*, arch: str, platform: str) -> bytes:
    """Render ``90-vm.conf`` so ``silvasonic-slot-first-boot.service`` runs in the VM rig."""
    env_parts = [f"SILVASONIC_SLOT_PLATFORM={platform}"]
    if arch != "arm64":
        env_parts.insert(0, "SILVASONIC_SLOT_DT_ROOT=/run/silvasonic-dt")
    lines = ["[Service]", f"Environment={' '.join(env_parts)}"]
    if arch != "arm64":
        lines.append("ExecCondition=")
        lines.append(
            "ExecCondition=/usr/bin/sh -c "
            "'test \"$(od -An -tx1 -N4 /run/silvasonic-dt/chosen/bootloader/tryboot "
            '2>/dev/null | tr -d " \\n")" != "00000001"\''
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


@pytest.mark.timeout(600)
def test_provision_written_disk_boots_and_records_in_vm_rig(
    slot_rehearsal: PreparedSlotRehearsal,
    open_rehearsal_vm: Callable[..., SlotRehearsalVm],
    tmp_path: Path,
) -> None:
    """R11: a sparse file written by ``deploy/provision`` boots in the VM rig and records."""
    from _provision import disks, writer, writer_child
    from silvasonic_layout import table

    # 1. Create a blank 64 GB sparse file as the target medium.
    disk_path = tmp_path / "provisioned-64gb.raw"
    with disk_path.open("wb") as fh:
        fh.truncate(64 * 1000**3)
    st = disk_path.stat()
    disk = disks.DiskInfo(
        name="vdb",
        path=str(disk_path),
        real_path=str(disk_path.resolve()),
        size_bytes=st.st_size,
        tran="usb",
        removable=True,
        disk_type="disk",
        model="VM Sparse Medium",
        serial="VM-PROV-001",
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
    )

    # 2. Write a minimal batch TOML referencing the signed rehearsal bundle and VM SSH key.
    batch_file = tmp_path / "vm-bench.toml"
    batch_file.write_text(
        f"""[batch]
id = "vm-bench"
bundle = "{slot_rehearsal.bundle_b_same}"
group = "vm-bench"
update_channel = "stable"

[defaults]
timezone = "UTC"
language = "en"
microphones_expected = 1
gateway_login = "vm-gw"
ssh_keys = ["{slot_rehearsal.ssh_public_key}"]

# What the rig is: 2 GiB of RAM, no fan, no USB-C supply.
[defaults.hardware]
ram_gib_min = 1
fan = false
power = "poe"

[[stations]]
name = "VM Bench One"
host = "{slot_rehearsal.hostname}"
""",
        encoding="utf-8",
    )

    secret_helper = tmp_path / "vm_secret_helper.py"
    secret_helper.write_text(
        f"""#!{sys.executable}
import json, sys
if sys.argv[1] == "gateway_login":
    print(json.dumps({{"user": "stationadmin", "password_hash": {_VM_TEST_BCRYPT_HASH!r}}}))
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    secret_helper.chmod(0o700)

    def _run_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
        plan = writer_child.load_write_plan(plan_path)
        return writer_child.execute_write_plan(
            plan,
            facts_reader=lambda: [disk],
            _allow_sparse_file_for_tests=True,
        )

    # The rehearsal releases pin stand-in models whose URLs answer nowhere.
    _models, model_cache = create_standin_models_cache(tmp_path / "model-source-cache")

    # 3. Write and verify the blank sparse disk via the real provisioning writer.
    result = writer.write_station(
        batch_file,
        device=disk_path,
        keyring_path=slot_rehearsal.signing_cert,
        cache_dir=tmp_path / "cache",
        model_cache=model_cache,
        secret_command=[str(secret_helper)],
        facts_reader=lambda: [disk],
        confirm_fn=lambda _prompt: "y",
        child_runner=_run_child,
        required_platform=slot_rehearsal.platform,
        _allow_sparse_file_for_tests=True,
    )
    parsed = table.parse_gpt(disk_path)
    assert str(parsed.disk_guid) == result.gpt_guid

    # Inject only what the rig needs: the device-tree drop-in and its root login. The written
    # medium lets nobody but the batch file's operator in, as ``station``.
    dropin = _render_first_boot_vm_dropin(
        arch=slot_rehearsal.arch,
        platform=slot_rehearsal.platform,
    )
    dropin_path = "/etc/systemd/system/silvasonic-slot-first-boot.service.d/90-vm.conf"
    for root_part in ("root-a", "root-b"):
        inject_root_files(disk_path, root_part, files={dropin_path: dropin})
    root_login = "/host/ssh/authorized_keys/root"
    assert read_ext4_file_optional(disk_path, "data", root_login) is None
    inject_root_files(
        disk_path, "data", files={root_login: slot_rehearsal.ssh_public_key.read_bytes()}
    )

    # 4. First boot: slot A passes acceptance and arms the one trial of slot B.
    vm = open_rehearsal_vm(disk_path, case_name="case-pv3-written-disk-boots-and-records")
    plan_a = vm.start(boot_timeout=180.0, wait_ssh=False, wait_systemd=False)
    assert (plan_a.partition_index, plan_a.tryboot) == (3, False)
    exit_a = vm.wait_for_exit(timeout=240.0)
    assert exit_a.exit_kind == "guest_reset", exit_a

    # 5. Second boot: slot B passes its trial, both slots are confirmed, and the station records.
    plan_b = vm.start(boot_timeout=180.0, wait_systemd=True)
    assert (plan_b.partition_index, plan_b.tryboot) == (4, True)
    status = vm.wait_for_trial_confirmation(timeout=180.0)
    assert status["confirmed_slot"] == "b"
    assert status["slots"]["a"]["confirmed_once"] is True
    assert status["slots"]["b"]["confirmed_once"] is True
    assert "first_boot" not in status
    bench = json.loads(vm.exec(["cat", "/data/update/hardware-check.json"], check=True).stdout)
    assert bench["overall"] in ("ok", "warn"), bench
    assert bench["expected"]["ram_gib_min"] == 1
    assert bench["expected"]["fan"] is False
    assert bench["expected"]["power"] == "poe"
    vm.exec_as_user("station", ["true"], check=True)
    vm.wait_for_recorder_segment_after_boot(timeout=120.0)
    vm.shutdown(timeout=60.0)
    assert read_ext4_file_optional(disk_path, "data", "/update/provisioned.json") is None
