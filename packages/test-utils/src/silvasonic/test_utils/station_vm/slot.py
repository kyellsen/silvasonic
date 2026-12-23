"""ADR-0056 §6.3 A/B slot rig: partition layout, GRUB grubenv, grub.cfg, and state machine (R4).

Implements the two-root, one-data-partition disk layout and the attempt-counting
GRUB boot loader standing in for the Raspberry Pi 5's ``tryboot`` firmware:
- ``SILVA_ESP``    (FAT32): GRUB EFI binary, ``grub.cfg``, and 1024-byte ``grubenv``
- ``SILVA_ROOT_A`` (ext4):  Root filesystem slot A
- ``SILVA_ROOT_B`` (ext4):  Root filesystem slot B
- ``SILVA_DATA``   (ext4):  Shared data partition holding ``var-lib/`` and ``etc-silvasonic/``
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from silvasonic.test_utils.station_vm.errors import VmError

#: Fixed byte size of a GRUB environment block (``grubenv``).
GRUBENV_SIZE_BYTES: int = 1024
_GRUBENV_HEADER: bytes = b"# GRUB Environment Block\n"
_VALID_SLOTS: frozenset[str] = frozenset({"A", "B"})


@dataclasses.dataclass(frozen=True)
class SlotPartitionSpec:
    """Declarative GPT partition specification for the ADR-0056 §6.3 slot disk."""

    index: int
    label: str
    filesystem: str
    size_mib: int | None
    role: str


@dataclasses.dataclass(frozen=True)
class SlotState:
    """State stored in the A/B slot rig's ``grubenv`` block."""

    slot_default: str = "A"
    slot_try: str = ""
    slot_attempts_left: int = 0
    slot_booted: str = "A"

    def request_try(self, target_slot: str, *, attempts: int = 2) -> SlotState:
        """Schedule a try-boot of ``target_slot`` for ``attempts`` boots before fallback."""
        if target_slot not in _VALID_SLOTS:
            raise VmError(f"invalid target slot: {target_slot!r}")
        if attempts < 1 or attempts > 3:
            raise VmError(f"slot try attempts must be 1..3, got {attempts}")
        return SlotState(
            slot_default=self.slot_default,
            slot_try=target_slot,
            slot_attempts_left=attempts,
            slot_booted=self.slot_booted,
        )

    def confirm(self) -> SlotState:
        """Promote the currently booted slot to ``slot_default`` and clear ``slot_try``."""
        if self.slot_booted not in _VALID_SLOTS:
            raise VmError(f"cannot confirm invalid booted slot: {self.slot_booted!r}")
        return SlotState(
            slot_default=self.slot_booted,
            slot_try="",
            slot_attempts_left=0,
            slot_booted=self.slot_booted,
        )

    def to_grubenv_dict(self) -> dict[str, str]:
        """Serialize into string key/value pairs suitable for ``grubenv``."""
        return {
            "slot_default": self.slot_default,
            "slot_try": self.slot_try,
            "slot_attempts_left": str(self.slot_attempts_left),
            "slot_booted": self.slot_booted,
        }


def build_slot_disk_layout() -> tuple[SlotPartitionSpec, ...]:
    """Return the four-partition GPT layout of the ADR-0056 §6.3 A/B slot disk."""
    return (
        SlotPartitionSpec(1, "SILVA_ESP", "vfat", 512, "EFI System Partition + GRUB + grubenv"),
        SlotPartitionSpec(2, "SILVA_ROOT_A", "ext4", 3072, "Root filesystem slot A"),
        SlotPartitionSpec(3, "SILVA_ROOT_B", "ext4", 3072, "Root filesystem slot B"),
        SlotPartitionSpec(
            4, "SILVA_DATA", "ext4", None, "Shared data root (/var/lib/silvasonic, /etc/silvasonic)"
        ),
    )


def parse_grubenv(raw: bytes) -> dict[str, str]:
    """Parse a 1024-byte GRUB ``grubenv`` block into a key/value dictionary."""
    if len(raw) != GRUBENV_SIZE_BYTES:
        raise VmError(f"grubenv must be exactly {GRUBENV_SIZE_BYTES} bytes, got {len(raw)}")
    if not raw.startswith(_GRUBENV_HEADER):
        raise VmError("grubenv block is missing '# GRUB Environment Block' header")
    out: dict[str, str] = {}
    body = raw[len(_GRUBENV_HEADER) :].decode("utf-8")
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        out[key] = val
    return out


def serialize_grubenv(values: Mapping[str, str]) -> bytes:
    """Serialize ``values`` into an exact 1024-byte ``#``-padded GRUB ``grubenv`` block."""
    lines = [f"{k}={v}\n" for k, v in sorted(values.items()) if v != ""]
    body = _GRUBENV_HEADER + "".join(lines).encode("utf-8")
    if len(body) > GRUBENV_SIZE_BYTES:
        raise VmError(f"grubenv payload ({len(body)} bytes) exceeds {GRUBENV_SIZE_BYTES} bytes")
    return body + b"#" * (GRUBENV_SIZE_BYTES - len(body))


def arch_serial_console(arch: str) -> str:
    """Return the Linux kernel serial console device for ``arch``."""
    if arch == "amd64":
        return "ttyS0,115200n8"
    if arch == "arm64":
        return "ttyAMA0,115200n8"
    raise VmError(f"unsupported architecture for serial console: {arch!r}")


def render_grub_cfg(*, arch: str) -> str:
    """Render the attempt-counting GRUB config for the A/B slot rig (ADR-0056 §6.3)."""
    console = arch_serial_console(arch)
    return (
        "# Silvasonic VM A/B slot rig boot loader (ADR-0056 §6.3)\n"
        "set timeout=0\n"
        'set grubenv_file="($root)/EFI/debian/grubenv"\n'
        'load_env -f "$grubenv_file"\n'
        "\n"
        'if [ -z "$slot_default" ]; then\n'
        '  set slot_default="A"\n'
        "fi\n"
        "\n"
        'set selected_slot="$slot_default"\n'
        'if [ -n "$slot_try" ]; then\n'
        '  if [ "$slot_attempts_left" = "3" ]; then\n'
        '    set slot_attempts_left="2"\n'
        '    set selected_slot="$slot_try"\n'
        '    save_env -f "$grubenv_file" slot_attempts_left\n'
        '  elif [ "$slot_attempts_left" = "2" ]; then\n'
        '    set slot_attempts_left="1"\n'
        '    set selected_slot="$slot_try"\n'
        '    save_env -f "$grubenv_file" slot_attempts_left\n'
        '  elif [ "$slot_attempts_left" = "1" ]; then\n'
        '    set slot_attempts_left="0"\n'
        '    set selected_slot="$slot_try"\n'
        '    save_env -f "$grubenv_file" slot_attempts_left\n'
        "  else\n"
        '    set slot_try=""\n'
        '    set slot_attempts_left="0"\n'
        '    set selected_slot="$slot_default"\n'
        '    save_env -f "$grubenv_file" slot_try slot_attempts_left\n'
        "  fi\n"
        "fi\n"
        "\n"
        'set slot_booted="$selected_slot"\n'
        'save_env -f "$grubenv_file" slot_booted\n'
        "\n"
        'if [ "$selected_slot" = "B" ]; then\n'
        "  search --no-floppy --label --set=root_fs SILVA_ROOT_B\n"
        '  set root_label="SILVA_ROOT_B"\n'
        "else\n"
        "  search --no-floppy --label --set=root_fs SILVA_ROOT_A\n"
        '  set root_label="SILVA_ROOT_A"\n'
        "fi\n"
        "\n"
        f"linux ($root_fs)/boot/vmlinuz-slot root=LABEL=$root_label rw console={console} "
        "silvasonic.slot=$selected_slot\n"
        "initrd ($root_fs)/boot/initrd.img-slot\n"
        "boot\n"
    )


def simulate_grub_boot(state: SlotState) -> tuple[str, SlotState]:
    """Execute one boot step of ``render_grub_cfg()``'s exact attempt-counting logic.

    Returns ``(booted_slot, next_state)``.
    """
    default = state.slot_default if state.slot_default in _VALID_SLOTS else "A"
    slot_try = state.slot_try
    attempts = state.slot_attempts_left

    if slot_try in _VALID_SLOTS:
        if attempts > 0:
            selected = slot_try
            attempts -= 1
        else:
            selected = default
            slot_try = ""
            attempts = 0
    else:
        selected = default
        slot_try = ""
        attempts = 0

    return selected, SlotState(
        slot_default=default,
        slot_try=slot_try,
        slot_attempts_left=attempts,
        slot_booted=selected,
    )
