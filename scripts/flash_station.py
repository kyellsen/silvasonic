#!/usr/bin/env python3
"""Write an operating system image to a Raspberry Pi 5's NVMe over USB.

No SD card and no Raspberry Pi Imager session: the Pi is put into USB boot
(``rpiboot``), its NVMe then shows up on this machine as a USB disk, and the
image goes straight onto it. The first-boot configuration (hostname, one user,
that user's SSH key) is written to the image's boot partition, where the
image's cloud-init reads it. It runs on the control machine with the system
Python: standard library only.

Usage:
    python3 scripts/flash_station.py --hostname silvasonic-proto --ssh-key ~/.ssh/id_ed25519.pub

    1. Unplug the Pi's power, PoE included.
    2. Hold its power button, connect its USB-C port to this machine, release.
    3. Run the command; it asks for the sudo password and, before it writes,
       for the name of the disk it found.
    4. Unplug USB, connect Ethernet and the power supply. After its first boot
       the station answers at ``ssh <user>@<hostname>.local``.

Without ``--image`` it downloads the current Raspberry Pi OS Lite (64-bit) and
checks it against the published SHA-256. ``--dry-run`` stops before anything
touches USB or a disk and prints the first-boot configuration.

What it does not do yet: change the bootloader's boot order. A Pi 5 tries the
SD card first and the NVMe second, so with an empty card slot it boots the
NVMe as it is.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

LATEST_IMAGE_URL = "https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
DEFAULT_CACHE_DIR = Path("/var/tmp/silvasonic-station-image")
# The boot image of the usbboot project that exports the Pi's own block
# devices as USB mass storage. It ships beside the rpiboot binary.
GADGET = "mass-storage-gadget64"
# What the station user needs before the prototype playbook runs: sudo for the
# packages, audio so that the Recorder may open a microphone without a reboot.
USER_GROUPS = ("adm", "audio", "sudo", "users")
GIB = 1024**3
APPEAR_TIMEOUT_S = 120
# A Pi that is connected takes rpiboot's files within about fifteen seconds.
RPIBOOT_TIMEOUT_S = 120
TIMEOUT_EXIT_CODE = 124  # what timeout(1) returns when it had to end the command
SETTLE_S = 4

HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")
PUBLIC_KEY_RE = re.compile(r"^(ssh-(ed25519|rsa)|ecdsa-sha2-\S+|sk-\S+) [A-Za-z0-9+/=]+( .*)?$")


class FlashError(Exception):
    """A condition under which nothing may be written."""


@dataclass(frozen=True)
class Disk:
    """One whole block device as ``lsblk`` reports it."""

    name: str
    size: int
    tran: str
    model: str

    @property
    def path(self) -> str:
        """The device node."""
        return f"/dev/{self.name}"

    def describe(self) -> str:
        """Name, model and size for a human."""
        return f"{self.path}  {self.model or 'unknown model'}  {self.size / GIB:.1f} GiB"


# ---------------------------------------------------------------------------
# First-boot configuration
# ---------------------------------------------------------------------------


def read_public_keys(path: Path) -> list[str]:
    """Read the public keys of a ``.pub`` or ``authorized_keys`` file.

    Raises:
        FlashError: if the file holds no public key or anything that is not one.
    """
    keys = [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not keys:
        raise FlashError(f"{path} holds no public key.")
    for key in keys:
        if not PUBLIC_KEY_RE.match(key):
            raise FlashError(f"{path} holds a line that is not an SSH public key.")
    return keys


def build_user_data(hostname: str, user: str, public_keys: list[str]) -> str:
    """Render the cloud-init user-data for a station's first boot.

    One user who logs in with a key only and may use sudo without a password,
    as the prototype playbook expects. Every value is written as a JSON
    string, which YAML reads as it stands.

    Raises:
        FlashError: if the hostname or the user name is not a valid one.
    """
    if not HOSTNAME_RE.match(hostname):
        raise FlashError(f"{hostname!r} is not a hostname: lower-case letters, digits, hyphens.")
    if not USER_RE.match(user):
        raise FlashError(f"{user!r} is not a user name.")
    if not public_keys:
        raise FlashError("A station without an SSH key cannot be reached.")
    lines = [
        "#cloud-config",
        "# Written by scripts/flash_station.py of the Silvasonic repository.",
        f"hostname: {json.dumps(hostname)}",
        "manage_etc_hosts: true",
        "ssh_pwauth: false",
        "users:",
        f"  - name: {json.dumps(user)}",
        '    gecos: "Silvasonic station"',
        "    shell: /bin/bash",
        f"    groups: [{', '.join(USER_GROUPS)}]",
        "    lock_passwd: true",
        '    sudo: "ALL=(ALL) NOPASSWD:ALL"',
        "    ssh_authorized_keys:",
        *[f"      - {json.dumps(key)}" for key in public_keys],
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Image
# ---------------------------------------------------------------------------


def sha256_of(path: Path) -> str:
    """Hash a file without reading it into memory at once."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_latest_image(cache_dir: Path) -> Path:
    """Download the current Raspberry Pi OS Lite image unless the cache holds it.

    Raises:
        FlashError: if the file does not match the published SHA-256.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(LATEST_IMAGE_URL) as response:
        url = response.url
        target = cache_dir / url.rsplit("/", 1)[1]
        if not target.exists():
            print(f"Downloading {url}")
            partial = target.with_name(target.name + ".part")
            with partial.open("wb") as handle:
                shutil.copyfileobj(response, handle, 4 * 1024 * 1024)
            partial.rename(target)
    with urllib.request.urlopen(url + ".sha256") as response:
        expected = response.read().decode().split()[0]
    if sha256_of(target) != expected:
        raise FlashError(f"{target} does not match the published SHA-256; delete it and retry.")
    print(f"Image: {target} (SHA-256 verified)")
    return target


def image_size(image: Path) -> int:
    """Return the size of the image once written, in bytes."""
    if image.suffix != ".xz":
        return image.stat().st_size
    listing = subprocess.run(
        ["xz", "--robot", "--list", str(image)], check=True, capture_output=True, text=True
    ).stdout
    totals = next(line for line in listing.splitlines() if line.startswith("totals"))
    return int(totals.split("\t")[4])


# ---------------------------------------------------------------------------
# Disks
# ---------------------------------------------------------------------------


def parse_disks(lsblk_json: str) -> dict[str, Disk]:
    """Parse ``lsblk --json --bytes --nodeps -o NAME,SIZE,TRAN,MODEL,TYPE``."""
    disks = {}
    for entry in json.loads(lsblk_json)["blockdevices"]:
        if entry.get("type") != "disk":
            continue
        disks[entry["name"]] = Disk(
            name=entry["name"],
            size=int(entry.get("size") or 0),
            tran=entry.get("tran") or "",
            model=(entry.get("model") or "").strip(),
        )
    return disks


def list_disks() -> dict[str, Disk]:
    """Ask ``lsblk`` for the whole disks of this machine."""
    out = subprocess.run(
        ["lsblk", "--json", "--bytes", "--nodeps", "-o", "NAME,SIZE,TRAN,MODEL,TYPE"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return parse_disks(out)


def new_usb_disks(before: dict[str, Disk], after: dict[str, Disk]) -> list[Disk]:
    """Return the disks that appeared over USB and hold a medium.

    A disk this machine had before the Pi was attached is never a candidate,
    whatever its transport: the control machine's own drives are out of reach
    by construction, not by a size or model check.
    """
    return [
        disk
        for name, disk in sorted(after.items())
        if name not in before and disk.tran == "usb" and disk.size > 0
    ]


def choose_target(candidates: list[Disk], needed_bytes: int) -> Disk:
    """Pick the one disk the image goes to.

    Raises:
        FlashError: unless exactly one new disk is large enough.
    """
    fitting = [disk for disk in candidates if disk.size >= needed_bytes]
    if len(fitting) == 1:
        return fitting[0]
    listing = "\n".join(f"  {disk.describe()}" for disk in candidates) or "  none"
    if not fitting:
        raise FlashError(
            f"No new USB disk holds {needed_bytes / GIB:.1f} GiB. Found:\n{listing}\n"
            "Is the SSD seated, and its ribbon cable locked at both ends?"
        )
    raise FlashError(
        f"More than one new USB disk could take the image:\n{listing}\n"
        "Remove the SD card from the Pi, or name the disk with --device."
    )


def wait_for_candidates(before: dict[str, Disk]) -> list[Disk]:
    """Wait until the Pi's disks have appeared and the list stops changing."""
    deadline = time.monotonic() + APPEAR_TIMEOUT_S
    seen: list[Disk] = []
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        now = new_usb_disks(before, list_disks())
        if now != seen:
            seen, stable_since = now, time.monotonic()
        elif seen and time.monotonic() - stable_since >= SETTLE_S:
            return seen
        time.sleep(1)
    return seen


def partition(disk: Disk, number: int) -> str:
    """Return the device node of a partition of ``disk``."""
    separator = "p" if disk.name[-1].isdigit() else ""
    return f"{disk.path}{separator}{number}"


# ---------------------------------------------------------------------------
# Privileged steps
# ---------------------------------------------------------------------------


def sudo(*cmd: str, check: bool = True) -> None:
    """Run one command as root, with its output on the terminal."""
    subprocess.run(["sudo", *cmd], check=check)


def find_gadget(rpiboot: Path) -> Path:
    """Locate the mass-storage boot image that ships beside ``rpiboot``.

    Raises:
        FlashError: if the installation does not carry it.
    """
    gadget = rpiboot.resolve().parents[1] / "share" / "rpiboot" / GADGET
    if not gadget.is_dir():
        raise FlashError(f"{gadget} is missing; pass the directory with --gadget-dir.")
    return gadget


def unmount_all(disk: Disk) -> None:
    """Unmount whatever the desktop mounted from the disk."""
    out = subprocess.run(
        ["lsblk", "--json", "-o", "PATH,MOUNTPOINTS", disk.path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for entry in json.loads(out)["blockdevices"]:
        for child in [entry, *entry.get("children", [])]:
            if any(child.get("mountpoints") or []):
                sudo("umount", "--all-targets", child["path"], check=False)


def write_image(image: Path, disk: Disk) -> None:
    """Write the image to the disk and wait until it is on the medium."""
    reader = ["xz", "--decompress", "--stdout", str(image)] if image.suffix == ".xz" else None
    writer = [
        "sudo",
        "dd",
        f"of={disk.path}",
        "bs=4M",
        "iflag=fullblock",
        "oflag=direct",
        "conv=fsync",
        "status=progress",
    ]
    if reader is None:
        subprocess.run([*writer, f"if={image}"], check=True)
        return
    with subprocess.Popen(reader, stdout=subprocess.PIPE) as source:
        subprocess.run(writer, stdin=source.stdout, check=True)
        if source.wait() != 0:
            raise FlashError(f"xz failed on {image}; the disk holds a partial image.")


def seed_first_boot(disk: Disk, user_data: str) -> None:
    """Put the first-boot configuration on the image's boot partition.

    ``user-data`` is what the image's cloud-init reads from the boot
    partition; the empty ``ssh`` file is what its ``sshswitch`` unit takes as
    the order to start the SSH daemon.
    """
    sudo("blockdev", "--rereadpt", disk.path, check=False)
    sudo("udevadm", "settle")
    unmount_all(disk)
    with tempfile.TemporaryDirectory(prefix="silvasonic-bootfs-") as mountpoint:
        sudo("mount", "-o", f"uid={os.getuid()},gid={os.getgid()}", partition(disk, 1), mountpoint)
        try:
            boot = Path(mountpoint)
            if not (boot / "meta-data").exists():
                raise FlashError(
                    "The image's boot partition carries no cloud-init seed (meta-data); "
                    "this script configures images that read one, such as Raspberry Pi OS."
                )
            (boot / "user-data").write_text(user_data)
            (boot / "ssh").write_text("")
        finally:
            sudo("umount", mountpoint)
    sudo("sync")
    unmount_all(disk)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        description="Write an operating system image to a Raspberry Pi 5's NVMe over USB."
    )
    parser.add_argument("--hostname", required=True, help="the station's hostname")
    parser.add_argument("--user", default="silvasonic", help="the station's user (%(default)s)")
    parser.add_argument(
        "--ssh-key", required=True, type=Path, help="public key file that may log in as the user"
    )
    parser.add_argument(
        "--image", type=Path, help="image to write (.img or .img.xz) instead of the download"
    )
    parser.add_argument(
        "--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="where downloads are kept"
    )
    parser.add_argument("--device", help="the disk to write, if more than one appears (sdX)")
    parser.add_argument("--gadget-dir", type=Path, help=f"directory of the {GADGET} boot image")
    parser.add_argument(
        "--dry-run", action="store_true", help="stop before anything touches USB or a disk"
    )
    return parser.parse_args(argv)


def boot_usb_disk_mode(rpiboot: str, gadget: Path) -> None:
    """Send the Pi its USB disk mode with ``rpiboot``, giving up after a while.

    ``rpiboot`` waits without end, both for a Pi that never appears and for one
    that stops asking for files halfway, so ``timeout`` bounds it. It runs
    under sudo because it has to end a process that belongs to root.
    """
    result = subprocess.run(
        ["sudo", "timeout", str(RPIBOOT_TIMEOUT_S), rpiboot, "-d", str(gadget)],
        check=False,
    )
    if result.returncode == TIMEOUT_EXIT_CODE:
        raise FlashError(
            f"rpiboot did not finish within {RPIBOOT_TIMEOUT_S} s. Either no Pi in USB "
            "boot was found, or it stopped while loading its boot files. A Pi that "
            "stops is short of power or on a poor cable: use a short USB-C cable on a "
            "port of this machine itself, and take load off the Pi (usbboot, "
            "docs/troubleshooting.md)."
        )
    if result.returncode != 0:
        raise FlashError(f"rpiboot failed with exit code {result.returncode}.")


def flash(args: argparse.Namespace, image: Path, user_data: str) -> None:
    """Boot the Pi over USB, pick its disk, write and configure it."""
    rpiboot = shutil.which("rpiboot")
    if rpiboot is None:
        raise FlashError("rpiboot is not installed (machine catalogue: brew, rpiboot).")
    gadget = args.gadget_dir or find_gadget(Path(rpiboot))
    needed = image_size(image)

    before = list_disks()
    print(
        "\nUnplug the Pi's power, PoE included. Hold its power button, connect its\n"
        "USB-C port to this machine, release the button. Waiting for the Pi ...\n"
    )
    boot_usb_disk_mode(rpiboot, gadget)
    print("\nThe Pi is booting its USB disk mode; waiting for its disks ...")
    candidates = wait_for_candidates(before)
    if args.device:
        candidates = [disk for disk in candidates if disk.name == args.device.removeprefix("/dev/")]
    target = choose_target(candidates, needed)

    print(f"\nEverything on this disk will be overwritten:\n  {target.describe()}")
    if input(f"Type {target.name} to write it: ").strip() != target.name:
        raise FlashError("Not confirmed; nothing was written.")

    unmount_all(target)
    write_image(image, target)
    seed_first_boot(target, user_data)
    print(
        f"\nDone. Unplug USB, connect Ethernet and the power supply.\n"
        f"After its first boot: ssh {args.user}@{args.hostname}.local"
    )


def main(argv: list[str] | None = None) -> int:
    """Run the flash; return the process exit code."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        user_data = build_user_data(args.hostname, args.user, read_public_keys(args.ssh_key))
        image = args.image or fetch_latest_image(args.cache_dir)
        if not image.is_file():
            raise FlashError(f"{image} is not a file.")
        if args.dry_run:
            print(f"Would write {image_size(image) / GIB:.1f} GiB from {image}.")
            print(f"First-boot configuration (user-data):\n\n{user_data}")
            return 0
        flash(args, image, user_data)
    except FlashError as error:
        print(f"\nStopped: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"\nStopped: {' '.join(map(str, error.cmd))} failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
