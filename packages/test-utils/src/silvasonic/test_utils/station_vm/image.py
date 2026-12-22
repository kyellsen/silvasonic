"""Debian 13 cloud image pins, SHA-512 verification, content keys, and NoCloud seeds (R1).

The station VM uses Debian 13 (Trixie) ``generic`` cloud images — NOT
``genericcloud``, whose ``-cloud`` kernel disables ``CONFIG_SOUND`` and USB
gadget modules (``dummy_hcd``, ``usb_f_uac2``, ``snd_usb_audio``).

Downloads happen strictly in the build command (``just build-vm`` /
``python -m silvasonic.test_utils.station_vm build``) and every downloaded URL
is named in its output. Runtime test runs (``just test-vm``) only locate
already-built artifacts and fail loudly when they are absent.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from silvasonic.test_utils.station_box.bundle import host_arch
from silvasonic.test_utils.station_vm.errors import VM_ASSETS_DIR, VmError

#: Environment variable overrides for prepared VM artifacts (exported by build/CI).
VM_BASE_IMAGE_ENV: str = "SILVASONIC_VM_BASE_IMAGE"
VM_SLOT_IMAGE_ENV: str = "SILVASONIC_VM_SLOT_IMAGE"
VM_SSH_KEY_ENV: str = "SILVASONIC_VM_SSH_KEY"

#: Official Debian 13 (Trixie) cloud image index URL.
DEBIAN13_CLOUD_BASE_URL: str = "https://cloud.debian.org/images/cloud/trixie"

_SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
_RELEASE_RE = re.compile(r"^\d{8}-\d+$")
_CHUNK_BYTES = 1024 * 1024

#: Files hashed into the prepared base VM disk image content key.
_BASE_IMAGE_ASSET_FILES: tuple[str, ...] = (
    "vm_provision_base.sh",
    "vm_uac2_gadget.sh",
    "vm_signal_feeder.py",
    "vm_audio_verify.py",
    "vm_boot_measure.py",
    "vm_slotctl.py",
)

#: Files hashed into the prepared A/B slot disk image content key.
_SLOT_IMAGE_ASSET_FILES: tuple[str, ...] = (
    "build_slot_disk.sh",
    "vm_slotctl.py",
)


@dataclasses.dataclass(frozen=True)
class CloudImagePin:
    """One pinned Debian 13 generic cloud image entry (URL + SHA-512)."""

    arch: str
    release: str
    filename: str
    url: str
    sha512: str
    size_bytes: int | None = None


@dataclasses.dataclass(frozen=True)
class DownloadRecord:
    """Audit record of one cloud image resolution in the build command."""

    url: str
    path: Path
    sha512: str
    size_bytes: int
    downloaded: bool


@dataclasses.dataclass(frozen=True)
class PreparedVmArtifacts:
    """Prepared offline artifacts located by the VM test run command."""

    arch: str
    base_image: Path
    slot_image: Path
    ssh_private_key: Path
    ssh_public_key: Path


def _pins_file(assets_dir: Path = VM_ASSETS_DIR) -> Path:
    return assets_dir / "cloud_image_pins.json"


def load_cloud_image_pins(*, assets_dir: Path = VM_ASSETS_DIR) -> dict[str, CloudImagePin]:
    """Load Debian 13 generic cloud image pin entries keyed by architecture."""
    path = _pins_file(assets_dir)
    if not path.is_file():
        raise VmError(f"cloud image pins file not found: {path}")
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("images"), dict):
        raise VmError(f"malformed cloud image pins file: {path}")

    pins: dict[str, CloudImagePin] = {}
    for arch, entry in raw["images"].items():
        if not isinstance(entry, dict):
            raise VmError(f"malformed pin entry for arch={arch!r} in {path}")
        raw_size = entry.get("size_bytes")
        size_bytes = (
            int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else None
        )
        pins[str(arch)] = CloudImagePin(
            arch=str(arch),
            release=str(entry.get("release", "")).strip(),
            filename=str(entry.get("filename", "")).strip(),
            url=str(entry.get("url", "")).strip(),
            sha512=str(entry.get("sha512", "")).strip().lower(),
            size_bytes=size_bytes,
        )
    return pins


def validate_cloud_image_pin(pin: CloudImagePin) -> None:
    """Ensure ``pin`` names an immutable HTTPS Debian cloud image URL and 128-hex SHA-512."""
    if not pin.sha512:
        raise VmError(
            f"Debian 13 cloud image for {pin.arch} is not yet pinned with a SHA-512 digest. "
            "Run 'uv run python -m silvasonic.test_utils.station_vm resolve-pins --write' "
            "with network access to fetch official SHA512SUMS from cloud.debian.org."
        )
    if not _SHA512_RE.fullmatch(pin.sha512):
        raise VmError(
            f"invalid SHA-512 digest for {pin.arch} ({pin.filename!r}): "
            f"expected 128 lowercase hex characters, got {len(pin.sha512)}"
        )
    parsed = urllib.parse.urlparse(pin.url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise VmError(f"cloud image URL must use https://, got {pin.url!r}")
    if "/latest/" in parsed.path or pin.release == "latest" or not pin.release:
        raise VmError(
            f"cloud image URL must pin an immutable dated release, not 'latest': {pin.url!r}"
        )
    if not _RELEASE_RE.fullmatch(pin.release):
        raise VmError(f"cloud image release must match YYYYMMDD-BUILD, got {pin.release!r}")


def parse_sha512sums(text: str) -> dict[str, str]:
    """Parse a Debian ``SHA512SUMS`` manifest into ``{filename: sha512}``."""
    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, raw_name = parts[0].lower(), parts[1].strip()
        if raw_name.startswith("*"):
            raw_name = raw_name[1:]
        if _SHA512_RE.fullmatch(digest) and raw_name:
            entries[raw_name] = digest
    return entries


def resolve_debian_cloud_pins(
    *,
    write: bool = False,
    assets_dir: Path = VM_ASSETS_DIR,
    timeout: float = 30.0,
) -> tuple[dict[str, CloudImagePin], list[str]]:
    """Fetch official Debian 13 ``SHA512SUMS`` and resolve immutable release pins.

    Returns ``(pins, downloaded_urls)`` so callers can name every download in output.
    """
    downloaded: list[str] = []
    index_url = f"{DEBIAN13_CLOUD_BASE_URL}/"
    downloaded.append(index_url)
    with urllib.request.urlopen(index_url, timeout=timeout) as resp:
        index_html = resp.read().decode("utf-8", errors="replace")

    releases = sorted(set(re.findall(r'href="(\d{8}-\d+)/"', index_html)))
    if not releases:
        raise VmError(f"no dated Debian 13 cloud releases found at {index_url}")
    latest_release = releases[-1]

    sums_url = f"{DEBIAN13_CLOUD_BASE_URL}/{latest_release}/SHA512SUMS"
    downloaded.append(sums_url)
    with urllib.request.urlopen(sums_url, timeout=timeout) as resp:
        sums_text = resp.read().decode("utf-8")
    sums = parse_sha512sums(sums_text)

    resolved: dict[str, CloudImagePin] = {}
    for arch in ("amd64", "arm64"):
        filename = f"debian-13-generic-{arch}-{latest_release}.qcow2"
        digest = sums.get(filename)
        if not digest:
            raise VmError(f"{filename} missing from {sums_url}")
        pin = CloudImagePin(
            arch=arch,
            release=latest_release,
            filename=filename,
            url=f"{DEBIAN13_CLOUD_BASE_URL}/{latest_release}/{filename}",
            sha512=digest,
        )
        validate_cloud_image_pin(pin)
        resolved[arch] = pin

    if write:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "note": (
                "Debian 13 (Trixie) generic cloud images (NOT genericcloud, which disables "
                "CONFIG_SOUND). Pinned from official cloud.debian.org SHA512SUMS."
            ),
            "images": {
                arch: {
                    "release": pin.release,
                    "filename": pin.filename,
                    "url": pin.url,
                    "sha512": pin.sha512,
                }
                for arch, pin in sorted(resolved.items())
            },
        }
        _pins_file(assets_dir).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return resolved, downloaded


def verify_file_sha512(path: Path, expected_sha512: str) -> str:
    """Verify ``path`` against ``expected_sha512`` and return the computed digest."""
    expected = expected_sha512.strip().lower()
    if not _SHA512_RE.fullmatch(expected):
        raise VmError(f"invalid expected SHA-512 digest: {expected_sha512!r}")
    if not path.is_file():
        raise VmError(f"file missing for SHA-512 verification: {path}")

    digest = hashlib.sha512()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected:
        raise VmError(f"SHA-512 mismatch for {path}: expected {expected}, got {actual}")
    return actual


def _default_url_fetcher(url: str, dest: Path) -> None:
    """Download ``url`` to ``dest`` using stdlib urllib."""
    req = urllib.request.Request(url, headers={"User-Agent": "silvasonic-station-vm"})
    with urllib.request.urlopen(req, timeout=600.0) as resp, dest.open("wb") as out_fh:
        shutil.copyfileobj(resp, out_fh, _CHUNK_BYTES)


def download_pinned_cloud_image(
    pin: CloudImagePin,
    *,
    cache_dir: Path,
    fetcher: Callable[[str, Path], None] | None = None,
) -> tuple[Path, DownloadRecord]:
    """Ensure the pinned Debian 13 cloud image is cached and verified by SHA-512.

    Always verifies SHA-512 on both cached and freshly downloaded images, and
    removes any partial or corrupted download immediately on mismatch.
    """
    validate_cloud_image_pin(pin)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / pin.filename

    if target.is_file():
        verify_file_sha512(target, pin.sha512)
        actual_size = target.stat().st_size
        if pin.size_bytes is not None and actual_size != pin.size_bytes:
            raise VmError(
                f"size mismatch for {target}: expected {pin.size_bytes}, got {actual_size}"
            )
        return target, DownloadRecord(
            url=pin.url,
            path=target,
            sha512=pin.sha512,
            size_bytes=actual_size,
            downloaded=False,
        )

    part = target.with_name(f".{target.name}.partial.{os.getpid()}")
    fetch_fn = _default_url_fetcher if fetcher is None else fetcher
    try:
        fetch_fn(pin.url, part)
        verify_file_sha512(part, pin.sha512)
        actual_size = part.stat().st_size
        if pin.size_bytes is not None and actual_size != pin.size_bytes:
            raise VmError(f"size mismatch for {part}: expected {pin.size_bytes}, got {actual_size}")
        os.replace(part, target)
    except BaseException:
        if part.exists():
            part.unlink()
        raise

    return target, DownloadRecord(
        url=pin.url,
        path=target,
        sha512=pin.sha512,
        size_bytes=actual_size,
        downloaded=True,
    )


def compute_vm_base_image_key(
    pin: CloudImagePin,
    *,
    ssh_public_key: str = "",
    assets_dir: Path = VM_ASSETS_DIR,
) -> str:
    """Return a 16-hex-char content key for the prepared Debian 13 base VM image (L4, L5).

    Includes the pinned cloud image digest, the VM SSH public key, the rendered
    cloud-init user-data template, ``vm.py`` (base build sequence), and all
    guest assets.
    """
    digest = hashlib.sha256()
    digest.update(f"arch={pin.arch}\nrelease={pin.release}\nsha512={pin.sha512}\n".encode())
    pub_clean = ssh_public_key.strip()
    digest.update(f"ssh_pub={pub_clean}\n".encode())
    digest.update(b"CLOUD_INIT_USER_DATA\0")
    digest.update(render_cloud_init_user_data(pub_clean or "unassigned").encode("utf-8"))
    digest.update(b"\0")
    vm_mod = Path(__file__).resolve().parent / "vm.py"
    if vm_mod.is_file():
        digest.update(b"F:vm.py\0")
        digest.update(vm_mod.read_bytes())
        digest.update(b"\0")
    for name in _BASE_IMAGE_ASSET_FILES:
        path = assets_dir / name
        digest.update(f"F:{name}\0".encode())
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def compute_slot_image_key(
    *,
    base_key: str,
    arch: str,
    assets_dir: Path = VM_ASSETS_DIR,
) -> str:
    """Return a 16-hex-char content key for the prepared A/B slot disk image (M1).

    Hashes ``base_key``, ``arch``, the rendered GRUB configuration and initial
    ``grubenv`` bytes from ``slot.py``, ``slot.py`` itself, and slot assets.
    """
    from silvasonic.test_utils.station_vm import slot as slot_mod

    digest = hashlib.sha256()
    digest.update(f"base_key={base_key}\narch={arch}\n".encode())
    digest.update(b"GRUB_CFG\0")
    digest.update(slot_mod.render_grub_cfg(arch=arch).encode("utf-8"))
    digest.update(b"\0GRUBENV\0")
    digest.update(slot_mod.serialize_grubenv(slot_mod.SlotState().to_grubenv_dict()))
    digest.update(b"\0")
    slot_py = Path(slot_mod.__file__).resolve()
    if slot_py.is_file():
        digest.update(b"F:slot.py\0")
        digest.update(slot_py.read_bytes())
        digest.update(b"\0")
    for name in _SLOT_IMAGE_ASSET_FILES:
        path = assets_dir / name
        digest.update(f"F:{name}\0".encode())
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def render_cloud_init_user_data(public_key: str) -> str:
    """Render minimal NoCloud ``user-data`` injecting the VM root SSH key."""
    key_line = public_key.strip()
    if not key_line:
        raise VmError("SSH public key must not be empty")
    return (
        "#cloud-config\n"
        "disable_root: false\n"
        "ssh_pwauth: false\n"
        "users:\n"
        "  - name: root\n"
        "    ssh_authorized_keys:\n"
        f"      - {key_line}\n"
        "runcmd:\n"
        "  - [systemctl, enable, --now, ssh]\n"
    )


def render_cloud_init_meta_data(instance_id: str, *, hostname: str = "silvasonic-vm") -> str:
    """Render minimal NoCloud ``meta-data``."""
    return f"instance-id: {instance_id}\nlocal-hostname: {hostname}\n"


def ensure_nocloud_seed(
    output_iso: Path,
    *,
    public_key: str,
    instance_id: str,
) -> Path:
    """Build a rootless NoCloud ISO (volume ID ``cidata``) for cloud-init."""
    output_iso.parent.mkdir(parents=True, exist_ok=True)
    user_data = render_cloud_init_user_data(public_key)
    meta_data = render_cloud_init_meta_data(instance_id)

    with tempfile.TemporaryDirectory(dir=output_iso.parent, prefix=".seed-") as td:
        seed_dir = Path(td)
        (seed_dir / "user-data").write_text(user_data, encoding="utf-8")
        (seed_dir / "meta-data").write_text(meta_data, encoding="utf-8")

        xorriso = shutil.which("xorriso")
        genisoimage = shutil.which("genisoimage")
        mkisofs = shutil.which("mkisofs")
        cloud_localds = shutil.which("cloud-localds")

        if xorriso is not None:
            cmd = [
                xorriso,
                "-as",
                "mkisofs",
                "-quiet",
                "-output",
                str(output_iso),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(seed_dir),
            ]
        elif genisoimage is not None:
            cmd = [
                genisoimage,
                "-quiet",
                "-output",
                str(output_iso),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(seed_dir),
            ]
        elif mkisofs is not None:
            cmd = [
                mkisofs,
                "-quiet",
                "-output",
                str(output_iso),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(seed_dir),
            ]
        elif cloud_localds is not None:
            cmd = [
                cloud_localds,
                str(output_iso),
                str(seed_dir / "user-data"),
                str(seed_dir / "meta-data"),
            ]
        else:
            raise VmError(
                "No NoCloud ISO builder found on PATH (tried xorriso, genisoimage, mkisofs, "
                "cloud-localds)"
            )

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60.0, check=False)
        if proc.returncode != 0 or not output_iso.is_file():
            raise VmError(
                f"failed to create NoCloud seed ISO (exit {proc.returncode}): {proc.stderr.strip()}"
            )
    return output_iso


def ensure_ssh_keypair(key_dir: Path) -> tuple[Path, Path]:
    """Generate (or reuse) a dedicated ED25519 SSH keypair inside ``key_dir``."""
    key_dir.mkdir(parents=True, exist_ok=True)
    priv = key_dir / "id_ed25519"
    pub = key_dir / "id_ed25519.pub"
    if priv.is_file() and pub.is_file():
        os.chmod(priv, 0o600)
        return priv, pub

    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        raise VmError("ssh-keygen is required to create the VM test SSH keypair")
    if priv.exists():
        priv.unlink()
    if pub.exists():
        pub.unlink()
    proc = subprocess.run(
        [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", "silvasonic-vm", "-f", str(priv)],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0 or not priv.is_file() or not pub.is_file():
        raise VmError(f"ssh-keygen failed (exit {proc.returncode}): {proc.stderr.strip()}")
    os.chmod(priv, 0o600)
    return priv, pub


def find_uefi_firmware(arch: str) -> Path:
    """Locate the read-only UEFI CODE firmware file for ``arch`` on the host."""
    candidates_by_arch: dict[str, tuple[str, ...]] = {
        "amd64": (
            "/usr/share/OVMF/OVMF_CODE_4M.fd",
            "/usr/share/OVMF/OVMF_CODE.fd",
            "/usr/share/edk2/ovmf/OVMF_CODE.fd",
            "/usr/share/qemu/OVMF.fd",
        ),
        "arm64": (
            "/usr/share/AAVMF/AAVMF_CODE.fd",
            "/usr/share/edk2/aarch64/QEMU_EFI-pflash.raw",
            "/usr/share/qemu-efi-aarch64/QEMU_EFI.fd",
            "/usr/share/edk2/aarch64/QEMU_EFI.fd",
        ),
    }
    candidates = candidates_by_arch.get(arch)
    if candidates is None:
        raise VmError(f"unsupported VM architecture for UEFI firmware: {arch!r}")
    for raw in candidates:
        candidate = Path(raw)
        if candidate.is_file():
            return candidate
    raise VmError(
        f"UEFI firmware not found for {arch} (searched: {', '.join(candidates)}). "
        "Install ovmf (amd64) or qemu-efi-aarch64 (arm64)."
    )


def find_prepared_vm_artifacts(
    repo_root: Path,
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
    assets_dir: Path = VM_ASSETS_DIR,
) -> PreparedVmArtifacts:
    """Locate pre-built base VM image, slot disk image, and SSH key without building/downloading."""
    target_arch = arch or host_arch()
    source = os.environ if env is None else env

    env_base = source.get(VM_BASE_IMAGE_ENV, "").strip()
    env_slot = source.get(VM_SLOT_IMAGE_ENV, "").strip()
    env_key = source.get(VM_SSH_KEY_ENV, "").strip()

    images_root = repo_root / ".tmp" / "vm-images"
    if env_base and env_slot and env_key:
        base_img = Path(env_base).expanduser().resolve()
        slot_img = Path(env_slot).expanduser().resolve()
        priv_key = Path(env_key).expanduser().resolve()
    else:
        pins = load_cloud_image_pins(assets_dir=assets_dir)
        pin = pins.get(target_arch)
        if pin is None:
            raise VmError(f"no Debian 13 cloud image pin defined for arch={target_arch!r}")
        if not pin.sha512:
            raise VmError(
                f"station VM images are not built for {target_arch} (cloud image pin missing). "
                "Run 'just build-vm' first."
            )
        priv_key = images_root / "ssh" / "id_ed25519"
        pub_key_candidate = priv_key.with_suffix(".pub")
        pub_text = (
            pub_key_candidate.read_text(encoding="utf-8") if pub_key_candidate.is_file() else ""
        )
        base_key = compute_vm_base_image_key(pin, ssh_public_key=pub_text, assets_dir=assets_dir)
        slot_key = compute_slot_image_key(
            base_key=base_key, arch=target_arch, assets_dir=assets_dir
        )
        base_img = images_root / f"station-base-{base_key}-{target_arch}.qcow2"
        slot_img = images_root / f"station-slot-{slot_key}-{target_arch}.qcow2"

    pub_key = priv_key.with_suffix(".pub")
    missing = [str(p) for p in (base_img, slot_img, priv_key, pub_key) if not p.is_file()]
    if missing:
        raise VmError(
            "prepared station VM artifacts missing (run 'just build-vm' first; "
            f"'just test-vm' performs no downloads): {', '.join(missing)}"
        )

    return PreparedVmArtifacts(
        arch=target_arch,
        base_image=base_img,
        slot_image=slot_img,
        ssh_private_key=priv_key,
        ssh_public_key=pub_key,
    )
