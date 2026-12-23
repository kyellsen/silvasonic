"""CLI entry point for building, pinning, and inspecting station VM artifacts (R1)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from silvasonic.test_utils.station_box.bundle import (
    BoxError,
    compute_bundle_content_key,
    host_arch,
    resolve_prebuilt_bundle,
)
from silvasonic.test_utils.station_vm.bundles import ensure_vm_bundles
from silvasonic.test_utils.station_vm.errors import VmError
from silvasonic.test_utils.station_vm.image import (
    compute_slot_image_key,
    compute_vm_base_image_key,
    load_cloud_image_pins,
    resolve_debian_cloud_pins,
    validate_cloud_image_pin,
)
from silvasonic.test_utils.station_vm.slot_rehearsal import prepare_slot_rehearsal
from silvasonic.test_utils.station_vm.vm import (
    detect_kvm,
    ensure_builder_images_pulled,
    ensure_vm_base_image,
    ensure_vm_slot_image,
)


def main(argv: list[str] | None = None) -> int:
    """Run one station VM helper command."""
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.test_utils.station_vm",
        description="Build, pin, or inspect Debian 13 station VM images and bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_build = sub.add_parser(
        "build",
        help="Download pinned Debian 13 image and build base/slot VM disks and Stage 2 bundle.",
    )
    p_build.add_argument("--arch", default=None, help="Target architecture (amd64 or arm64).")
    p_build.add_argument(
        "--skip-bundle",
        action="store_true",
        help="Skip Stage 2 bundle preparation (when SILVASONIC_BOX_BUNDLE is built separately).",
    )
    p_pins = sub.add_parser(
        "resolve-pins",
        help="Fetch official Debian 13 SHA512SUMS from cloud.debian.org and print or write pins.",
    )
    p_pins.add_argument(
        "--write",
        action="store_true",
        help="Update station_vm/assets/cloud_image_pins.json in place.",
    )
    p_slots = sub.add_parser(
        "build-slots",
        help="Build cached A/B slot images, test certs, signed bundles, and base GPT disk.",
    )
    p_slots.add_argument("--arch", default=None, help="Target architecture (amd64 or arm64).")
    p_slots.add_argument(
        "--offline",
        action="store_true",
        help="Build slot images using only the already-populated APT cache.",
    )
    sub.add_parser("print-keys", help="Print content keys for base image, slot image, and bundle.")
    args = parser.parse_args(argv)

    repo_root = Path.cwd()
    try:
        if args.command == "resolve-pins":
            pins, downloaded = resolve_debian_cloud_pins(write=bool(args.write))
            for url in downloaded:
                print(f"DOWNLOAD: {url}", file=sys.stderr)
            print(
                json.dumps(
                    {
                        "written": bool(args.write),
                        "downloads": downloaded,
                        "pins": {
                            k: {"release": v.release, "url": v.url, "sha512": v.sha512}
                            for k, v in sorted(pins.items())
                        },
                    },
                    indent=2,
                )
            )
            return 0

        arch = str(args.arch) if getattr(args, "arch", None) else host_arch()

        if args.command == "print-keys":
            pins = load_cloud_image_pins()
            pin = pins.get(arch)
            if pin is None:
                raise VmError(f"no Debian 13 cloud image pin configured for arch={arch!r}")
            validate_cloud_image_pin(pin)
            pub_path = repo_root / ".tmp" / "vm-images" / "ssh" / "id_ed25519.pub"
            pub_text = pub_path.read_text(encoding="utf-8") if pub_path.is_file() else ""
            base_key = compute_vm_base_image_key(pin, ssh_public_key=pub_text)
            slot_key = compute_slot_image_key(base_key=base_key, arch=arch)
            print(
                json.dumps(
                    {
                        "arch": arch,
                        "kvm": detect_kvm(target_arch=arch),
                        "base_image_key": base_key,
                        "slot_image_key": slot_key,
                        "bundle_content_key": compute_bundle_content_key(repo_root, arch=arch),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "build-slots":
            prepared = prepare_slot_rehearsal(
                repo_root,
                arch=arch,
                offline_image_cache=bool(args.offline),
            )
            print(
                json.dumps(
                    {
                        "arch": prepared.arch,
                        "platform": prepared.platform,
                        "kvm": detect_kvm(target_arch=prepared.arch),
                        "rehearsal_dir": str(prepared.rehearsal_dir),
                        "base_disk": str(prepared.base_disk),
                        "ssh_key": str(prepared.ssh_private_key),
                        "signing_cert": str(prepared.signing_cert),
                        "bundle_b_same": str(prepared.bundle_b_same),
                        "bundle_b_schema": str(prepared.bundle_b_schema),
                        "bundle_unsigned": str(prepared.bundle_unsigned),
                        "bundle_foreign": str(prepared.bundle_foreign),
                        "bundle_tampered": str(prepared.bundle_tampered),
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "build":
            base_img, ssh_key, dl_rec, pin, downloads = ensure_vm_base_image(repo_root, arch=arch)
            pub_text = ssh_key.with_suffix(".pub").read_text(encoding="utf-8")
            base_key = compute_vm_base_image_key(pin, ssh_public_key=pub_text)
            slot_img = ensure_vm_slot_image(
                repo_root,
                base_image=base_img,
                base_key=base_key,
                ssh_key=ssh_key,
                arch=arch,
            )
            bundle_path = ""
            derived_manifest = ""
            slow_bundle = ""
            if not args.skip_bundle:
                if resolve_prebuilt_bundle() is None:
                    downloads.extend(ensure_builder_images_pulled(arch=arch))
                b_path, d_manifest, s_bundle = ensure_vm_bundles(repo_root, arch=arch)
                bundle_path = str(b_path)
                derived_manifest = str(d_manifest)
                slow_bundle = str(s_bundle)

            print(
                json.dumps(
                    {
                        "arch": arch,
                        "kvm": detect_kvm(target_arch=arch),
                        "cloud_image_url": dl_rec.url,
                        "cloud_image_sha512": dl_rec.sha512,
                        "cloud_image_downloaded": dl_rec.downloaded,
                        "downloads": downloads,
                        "base_image": str(base_img),
                        "slot_image": str(slot_img),
                        "ssh_key": str(ssh_key),
                        "bundle_path": bundle_path,
                        "derived_manifest": derived_manifest,
                        "slow_migration_bundle": slow_bundle,
                    }
                )
            )
            return 0
    except (VmError, BoxError) as exc:
        print(f"station-vm error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
