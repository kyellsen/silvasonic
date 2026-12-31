"""Unit tests for the A/B slot image build (ADR-0044 §5, package AB1).

Covers every requirement R1-R9 on fabricated roots and synthetic signed archives
without requiring host root, network access, or Podman:

- R1: Overlay trees (including AB2's single-line extension point), release
  installation cleanup (`current` fixed symlink, no installer records, empty
  mount points, public X.509 slot keyring), rootless container command, manifest.
- R2: Package list & lockfile diff/update, strict two-archive host allow-list,
  GPG signature verification of ``InRelease`` via ``gpgv``, download logging
  with host and byte size, and offline rebuilds from a populated cache.
- R3: Architecture parameter (``arm64`` vs ``amd64``) kept in one short table
  in both code and ``deploy/image/README.md``.
- R4: Single-source-of-truth persistence table compared row by row against
  ADR-0044 §5.2 and §5.3, deriving ``/etc/fstab``, mount dependency drop-ins,
  root mountpoints, and ``/data`` + ``/etc/machine-id`` seeding.
- R5: ``config.txt`` and ``cmdline-{a,b}.txt`` invariants proving boot
  partition N can only name root N and carries ``panic=10``,
  ``watchdog.open_timeout=120``, and ``cgroup_enable=memory``.
- R6: Static root checks (masked units, absent cloud-init/Podman/cron/compilers,
  fixed UIDs/GIDs, empty mount points, enablement links, no baked secrets).
- R7: Partition fit (512 MiB boot, 12 GiB root) and A-3 root cap (6 GiB), both
  sizes always printed.
- R8: ``systemd-fstab-generator`` execution on the image's ``fstab`` where
  available, plus explicit reporting when absent or when ``/sys`` is read-only.
- R9: ``justfile`` VM image recipe, ``deploy/image/README.md``, and manual
  arm64 GitHub Actions workflow ``.github/workflows/station-image.yml``.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_image  # noqa: E402

_DEPLOY_IMAGE = _ROOT / "deploy" / "image"
_ADR_0044 = _ROOT / "docs" / "adr" / "0044-rollout-and-updates.md"
_SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


# ---------------------------------------------------------------------------
# Helpers for fabricated roots and synthetic GPG-signed archives
# ---------------------------------------------------------------------------


def _parse_markdown_table(text: str, anchor: str) -> list[list[str]]:
    """Return data rows of the first Markdown table following ``anchor``."""
    idx = text.index(anchor)
    lines = text[idx:].splitlines()
    rows: list[list[str]] = []
    in_table = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("| ") and stripped.endswith(" |"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if not in_table:
                in_table = True
                continue  # header row
            if all(set(cell) <= {"-", " ", ":"} for cell in cells):
                continue  # separator row
            rows.append(cells)
        elif in_table:
            break
    return rows


def _make_clean_fabricated_root(tmp_path: Path, *, arch: str = "arm64") -> Path:
    """Assemble a minimal fabricated root that satisfies every R1/R4/R6 invariant."""
    root = tmp_path / f"root-{arch}"
    root.mkdir(parents=True)

    entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")

    # Apply static overlay trees and Wi-Fi watchdog.
    build_image.apply_overlay_trees(root, _ROOT)
    build_image.install_wifi_watchdog(root, _ROOT)

    # Write derived fstab and mount dependency drop-ins.
    (root / "etc" / "fstab").write_text(build_image.render_fstab(entries), encoding="utf-8")
    for rel_path, content in build_image.render_mount_dropins(entries).items():
        dest = root / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    # Seed empty root mount points and empty /etc/machine-id.
    build_image.seed_root_mountpoints(root, entries)

    # Fixed /etc/passwd and /etc/group matching FIXED_ACCOUNTS.
    passwd_lines = [
        "root:x:0:0:root:/root:/bin/bash",
        "silvasonic:x:450:450:Silvasonic Station Service:/var/lib/silvasonic:/usr/sbin/nologin",
        "caddy:x:451:451:Caddy web server:/var/lib/caddy:/usr/sbin/nologin",
        "systemd-timesync:x:452:452:systemd Time Sync:/var/lib/systemd/timesync:/usr/sbin/nologin",
        "silvasonic-update-fetch:x:454:454:Update Fetcher:/data/update-spool:/usr/sbin/nologin",
        "station:x:1000:1000:Silvasonic Station Operator:/home/station:/bin/bash",
    ]
    group_lines = [
        "root:x:0:",
        "adm:x:4:station",
        "sudo:x:27:station",
        "audio:x:29:station",
        "silvasonic:x:450:",
        "caddy:x:451:",
        "systemd-timesync:x:452:",
        "systemd-journal:x:453:station",
        "silvasonic-update-fetch:x:454:",
        "station:x:1000:",
    ]
    (root / "etc" / "passwd").write_text("\n".join(passwd_lines) + "\n", encoding="utf-8")
    (root / "etc" / "group").write_text("\n".join(group_lines) + "\n", encoding="utf-8")

    # Release tree and fixed `current` symlink.
    release_id = "0.9.5+deadbeef"
    release_dir = root / "opt" / "silvasonic" / "releases" / release_id
    (release_dir / "bin").mkdir(parents=True)
    (release_dir / "bin" / "silvasonic-recorder").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "opt" / "silvasonic" / "current").symlink_to(f"releases/{release_id}")

    # Release units and vendor units referenced by enablement links.
    sys_dir = root / "etc" / "systemd" / "system"
    vendor_dir = root / "usr" / "lib" / "systemd" / "system"
    sys_dir.mkdir(parents=True, exist_ok=True)
    vendor_dir.mkdir(parents=True, exist_ok=True)
    (sys_dir / "silvasonic.target").write_text("[Unit]\nDescription=Silvasonic\n", encoding="utf-8")
    for vendor_unit in (
        "caddy.service",
        "NetworkManager.service",
        "ssh.service",
        "systemd-timesyncd.service",
    ):
        (vendor_dir / vendor_unit).write_text(
            f"[Unit]\nDescription={vendor_unit}\n", encoding="utf-8"
        )

    # Minimal dpkg status database with no forbidden packages.
    dpkg_dir = root / "var" / "lib" / "dpkg"
    dpkg_dir.mkdir(parents=True, exist_ok=True)
    (dpkg_dir / "status").write_text(
        "Package: systemd\nStatus: install ok installed\nVersion: 257.5-2\n\n"
        "Package: caddy\nStatus: install ok installed\nVersion: 2.6.2-10\n\n",
        encoding="utf-8",
    )

    # Masked units, enablement links, and post-install cleanup.
    build_image.create_masked_units(root)
    build_image.create_enablement_links(root)
    build_image.cleanup_root_after_install(root, entries)

    return root


def _generate_ephemeral_gpg_key(gnupg_home: Path, keyring_out: Path) -> None:
    """Create a throwaway RSA key in ``gnupg_home`` and export its public keyring."""
    gnupg_home.mkdir(parents=True, exist_ok=True)
    gnupg_home.chmod(0o700)
    env = {**os.environ, "GNUPGHOME": str(gnupg_home)}
    batch = (
        "%no-protection\n"
        "Key-Type: RSA\n"
        "Key-Length: 2048\n"
        "Name-Real: Silvasonic Test Archive\n"
        "Name-Email: test-archive@example.invalid\n"
        "Expire-Date: 0\n"
        "%commit\n"
    )
    subprocess.run(
        ["gpg", "--batch", "--quiet", "--gen-key"],
        input=batch,
        text=True,
        check=True,
        env=env,
        capture_output=True,
    )
    exported = subprocess.run(
        ["gpg", "--batch", "--quiet", "--export"],
        check=True,
        env=env,
        capture_output=True,
    )
    keyring_out.write_bytes(exported.stdout)


def _clearsign_text(gnupg_home: Path, text: str) -> bytes:
    """Clearsign ``text`` using the key in ``gnupg_home``."""
    env = {**os.environ, "GNUPGHOME": str(gnupg_home)}
    res = subprocess.run(
        ["gpg", "--batch", "--yes", "--quiet", "--clearsign"],
        input=text.encode("utf-8"),
        check=True,
        env=env,
        capture_output=True,
    )
    return res.stdout


def _make_synthetic_deb(path: Path, files: dict[str, bytes]) -> Path:
    """Create a real POSIX ``ar`` ``.deb`` archive with ``debian-binary`` and ``data.tar.xz``."""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:xz") as tf:
        for rel, content in sorted(files.items()):
            info = tarfile.TarInfo(name=f"./{rel.lstrip('/')}")
            info.size = len(content)
            info.mode = 0o755 if rel.startswith(("usr/bin/", "usr/sbin/")) else 0o644
            tf.addfile(info, io.BytesIO(content))
    data_xz = tar_buf.getvalue()

    def _ar_member(name: str, payload: bytes) -> bytes:
        hdr = f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(payload):<10}`\n".encode("ascii")
        assert len(hdr) == 60
        pad = b"\n" if len(payload) % 2 == 1 else b""
        return hdr + payload + pad

    ar_bytes = (
        b"!<arch>\n" + _ar_member("debian-binary", b"2.0\n") + _ar_member("data.tar.xz", data_xz)
    )
    path.write_bytes(ar_bytes)
    return path


# ---------------------------------------------------------------------------
# R1: Overlay trees, installer cleanup, slot keyring, container cmd, manifest
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR1ImageAssembly:
    def test_overlay_trees_exposes_single_line_extension_point_for_ab2(
        self, tmp_path: Path
    ) -> None:
        assert tuple(build_image.ROOT_OVERLAY_TREES) == (
            Path("deploy/image/rootfs"),
            Path("deploy/slot"),
        )

        # One extra tree (`deploy/slot`) alongside `deploy/image/rootfs`.
        fake_repo = tmp_path / "repo"
        (fake_repo / "deploy" / "image" / "rootfs" / "etc").mkdir(parents=True)
        (fake_repo / "deploy" / "image" / "rootfs" / "etc" / "hostname").write_text(
            "silvasonic\n", encoding="utf-8"
        )
        (fake_repo / "deploy" / "slot" / "usr" / "local" / "sbin").mkdir(parents=True)
        slot_tool = fake_repo / "deploy" / "slot" / "usr" / "local" / "sbin" / "silvasonic-slot"
        slot_tool.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        slot_tool.chmod(0o755)

        root = tmp_path / "root"
        root.mkdir()
        copied = build_image.apply_overlay_trees(
            root,
            fake_repo,
            trees=(Path("deploy/image/rootfs"), Path("deploy/slot")),
        )
        assert "etc/hostname" in copied
        assert "usr/local/sbin/silvasonic-slot" in copied
        installed = root / "usr" / "local" / "sbin" / "silvasonic-slot"
        assert installed.is_file()
        assert installed.stat().st_mode & 0o111

    def test_overlay_trees_skips_top_level_readme_md(self, tmp_path: Path) -> None:
        fake_repo = tmp_path / "repo"
        (fake_repo / "deploy" / "slot" / "usr" / "local" / "sbin").mkdir(parents=True)
        (fake_repo / "deploy" / "slot" / "README.md").write_text("# Slot docs\n", encoding="utf-8")
        slot_tool = fake_repo / "deploy" / "slot" / "usr" / "local" / "sbin" / "silvasonic-slot"
        slot_tool.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        slot_tool.chmod(0o755)

        root = tmp_path / "root"
        root.mkdir()
        copied = build_image.apply_overlay_trees(
            root,
            fake_repo,
            trees=(Path("deploy/slot"),),
        )
        assert "usr/local/sbin/silvasonic-slot" in copied
        assert "README.md" not in copied
        assert not (root / "README.md").exists()

    def test_cleanup_removes_installer_records_previous_secrets_and_empties_mounts(
        self, tmp_path: Path
    ) -> None:
        root = _make_clean_fabricated_root(tmp_path)
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")

        # Seed the exact artefacts `install.py --root` and openssh-server leave behind.
        (root / "var" / "lib" / "silvasonic-install").mkdir(parents=True)
        (root / "var" / "lib" / "silvasonic-install" / "managed-host-files.json").write_text(
            "{}\n", encoding="utf-8"
        )
        (root / "opt" / "silvasonic" / "previous").symlink_to("releases/0.9.4+00000000")
        (root / "etc" / "silvasonic" / "credentials").mkdir(parents=True)
        (root / "etc" / "silvasonic" / "credentials" / "encryption-key").write_text(
            "secret-must-never-ship\n", encoding="utf-8"
        )
        (root / "etc" / "silvasonic" / "gateway.env").write_text(
            "SILVASONIC_GATEWAY_USER=admin\n", encoding="utf-8"
        )
        (root / "var" / "lib" / "silvasonic" / "database").mkdir(parents=True)
        (root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db").write_bytes(b"db")
        (root / "run").mkdir(exist_ok=True)
        (root / "run" / "silvasonic-install.lock").write_text("123\n", encoding="utf-8")
        (root / "etc" / "ssh").mkdir(parents=True, exist_ok=True)
        (root / "etc" / "ssh" / "ssh_host_ed25519_key").write_text("PRIVATE\n", encoding="utf-8")

        (root / "var" / "lib" / "dbus").mkdir(parents=True)
        (root / "var" / "lib" / "dbus" / "machine-id").write_text("0" * 32 + "\n", "utf-8")

        # Before cleanup, static checks MUST fail on every one of those leftovers.
        before = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert len(before) >= 7
        assert any("/var/lib/dbus/machine-id" in finding for finding in before)

        build_image.cleanup_root_after_install(root, entries)

        assert not (root / "var" / "lib" / "silvasonic-install").exists()
        assert not (root / "opt" / "silvasonic" / "previous").exists()
        assert list((root / "etc" / "silvasonic").iterdir()) == []
        assert list((root / "var" / "lib" / "silvasonic").iterdir()) == []
        assert not (root / "run" / "silvasonic-install.lock").exists()
        assert list((root / "etc" / "ssh").glob("ssh_host_*")) == []
        assert (root / "etc" / "resolv.conf").is_symlink()
        assert os.readlink(root / "etc" / "resolv.conf") == "/run/NetworkManager/resolv.conf"
        assert (root / "etc" / "localtime").is_symlink()
        assert os.readlink(root / "etc" / "localtime") == "/usr/share/zoneinfo/UTC"
        assert (root / "etc" / "machine-id").read_bytes() == b""
        assert os.readlink(root / "var" / "lib" / "dbus" / "machine-id") == "/etc/machine-id"

        after = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert after == []

    def test_slot_keyring_accepts_public_cert_and_refuses_private_key(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        pub = tmp_path / "slot-keyring.pem"
        pub.write_text(
            "-----BEGIN CERTIFICATE-----\nMIIBFAKECERTDATA\n-----END CERTIFICATE-----\n",
            encoding="utf-8",
        )
        dest = build_image.install_slot_keyring(root, pub)
        assert dest == root / "usr" / "share" / "silvasonic" / "slot-keyring.pem"
        assert dest.read_text(encoding="utf-8") == pub.read_text(encoding="utf-8")
        # The switcher of the same image must look for the key where the build puts it.
        switcher = _ROOT / "deploy/slot/usr/local/libexec/silvasonic_slot"
        for module in ("cli.py", "switcher.py"):
            assert f'"/{dest.relative_to(root)}"' in (switcher / module).read_text(encoding="utf-8")

        priv = tmp_path / "bad.pem"
        priv.write_text(
            "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----\n",
            encoding="utf-8",
        )
        with pytest.raises(build_image.ImageBuildError, match="private key"):
            build_image.install_slot_keyring(root, priv)

    def test_rootless_container_command_runs_offline_as_container_uid_zero(
        self, tmp_path: Path
    ) -> None:
        bundle = tmp_path / "bundle.tar.zst"
        bundle.write_bytes(b"zst")
        out_dir = tmp_path / "out"
        cache_dir = tmp_path / "cache"
        cmd = build_image.build_container_command(
            runtime="podman",
            repo_root=_ROOT,
            bundle_path=bundle,
            output_dir=out_dir,
            cache_dir=cache_dir,
            arch="amd64",
        )
        assert cmd[0] == "podman"
        assert "--network=none" in cmd
        assert "--user=0:0" in cmd
        assert build_image.BUILDER_IMAGE_TAG in cmd
        assert "--in-container" in cmd
        assert "sudo" not in cmd

    def test_builder_image_is_imported_from_locked_debs_without_docker_io_or_apt_get(
        self, tmp_path: Path
    ) -> None:
        """M1: builder container imports locked deb.debian.org .debs, never docker.io or apt-get."""
        assert not (_DEPLOY_IMAGE / "Containerfile.builder").exists(), (
            "Containerfile.builder must not pull from docker.io or run unlogged apt-get"
        )
        for required_pkg in (
            "python3",
            "zstd",
            "dosfstools",
            "mtools",
            "e2fsprogs",
            "systemd",
            "dpkg",
            "tar",
        ):
            assert required_pkg in build_image.BUILDER_PACKAGES

        deb_path = _make_synthetic_deb(
            tmp_path / "mtools_4.0_amd64.deb",
            {"usr/bin/mcopy": b"#!/bin/sh\nexit 0\n"},
        )
        tar_out = build_image.build_builder_tar_from_debs(
            [deb_path], tmp_path / "builder.tar", arch="amd64"
        )
        with tarfile.open(tar_out, "r:") as tf:
            names = set(tf.getnames())
            assert "usr/bin/mcopy" in names
            assert "bin" in names  # usrmerge symlink

        # `podman import` refuses a path that occurs twice; dash brings its own /usr/bin/sh.
        dash = _make_synthetic_deb(
            tmp_path / "dash_0.5_amd64.deb",
            {"usr/bin/dash": b"#!/bin/true\n", "usr/bin/sh": b"#!/bin/true\n"},
        )
        with_dash = build_image.build_builder_tar_from_debs(
            [deb_path, dash], tmp_path / "dash.tar", arch="amd64"
        )
        with tarfile.open(with_dash, "r:") as tf:
            listed = tf.getnames()
        assert len(listed) == len(set(listed))
        assert "usr/bin/sh" in listed
        with pytest.raises(build_image.ImageBuildError, match="usr/bin/mcopy"):
            build_image.build_builder_tar_from_debs(
                [deb_path, deb_path], tmp_path / "twice.tar", arch="amd64"
            )

        # ensure_builder_image imports the local tar with zero docker.io pull or podman build.
        invoked: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            invoked.append(list(cmd))
            if cmd[1:3] == ["image", "exists"]:
                return subprocess.CompletedProcess(cmd, 1, b"", b"")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        tag = build_image.ensure_builder_image(
            "podman",
            builder_deb_paths=[deb_path],
            arch="amd64",
            work_dir=tmp_path / "bwork",
            runner=fake_run,
        )
        assert tag.startswith(f"{build_image.BUILDER_IMAGE_TAG}-")

        # L3: other locked packages are another image; a stale one is never reused.
        other_deb = _make_synthetic_deb(
            tmp_path / "mtools_4.1_amd64.deb",
            {"usr/bin/mcopy": b"#!/bin/sh\nexit 1\n"},
        )
        other_tag = build_image.ensure_builder_image(
            "podman",
            builder_deb_paths=[other_deb],
            arch="amd64",
            work_dir=tmp_path / "bwork",
            runner=lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, b"", b""),
        )
        assert other_tag != tag
        import_cmds = [c for c in invoked if len(c) >= 2 and c[1] == "import"]
        assert len(import_cmds) == 1, invoked
        assert not any(c[1] in {"build", "pull"} for c in invoked), invoked
        assert not any("docker.io" in tok for cmd in invoked for tok in cmd), invoked

    def test_state_of_the_first_boot_is_made_at_build_time(self, tmp_path: Path) -> None:
        """On a read-only root logind fails when its state directory is still to be made."""
        root = tmp_path / "root"
        units = root / "usr/lib/systemd/system"
        units.mkdir(parents=True)
        for name, body in {
            "systemd-logind.service": "StateDirectory=systemd/linger",
            "systemd-rfkill.service": "StateDirectory=systemd/rfkill",
            "secret.service": "StateDirectory=one two:alias\nStateDirectoryMode=0700",
            "capsule@.service": "DynamicUser=yes\nStateDirectory=capsules/%i",
        }.items():
            (units / name).write_text(f"[Service]\n{body}\n", encoding="utf-8")
        (root / "var/lib/systemd/rfkill").mkdir(parents=True)
        calls: list[list[str]] = []
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        build_image.create_first_boot_state(
            root, entries, runner=lambda cmd, **_kwargs: calls.append(cmd)
        )
        state = root / "var/lib"
        assert (state / "systemd/linger").stat().st_mode & 0o777 == 0o755
        assert (state / "one").stat().st_mode & 0o777 == 0o700
        assert (state / "two").is_dir()
        assert sorted(p.name for p in state.iterdir()) == ["one", "systemd", "two"]
        (tmpfiles,) = calls
        assert tmpfiles[:4] == ["systemd-tmpfiles", f"--root={root}", "--create", "--boot"]
        for path in ("/run", "/tmp", "/var/log", "/var/lib/silvasonic", "/etc/silvasonic"):
            assert f"--exclude-prefix={path}" in tmpfiles

    def test_installer_runs_the_stations_programs_inside_the_root(self, tmp_path: Path) -> None:
        """The builder has neither the station's account nor its libraries."""
        root, shims, tools = tmp_path / "root", tmp_path / "shims", tmp_path / "tools"
        tools.mkdir()
        chroot = tools / "chroot"
        chroot.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        chroot.chmod(0o755)
        build_image._create_install_shims(shims, root)

        def runuser(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(shims / "runuser"), *args],
                env={"PATH": f"{tools}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )

        binary = "opt/silvasonic/releases/x/bin/silvasonic-recorder"
        proc = runuser("-u", "450", "--", f"{root}/{binary}", "--version")
        assert proc.stdout.splitlines() == [
            "--userspec=450",
            str(root),
            f"/{binary}",
            "--version",
        ]
        assert runuser("-l", "silvasonic").returncode != 0

    def test_verify_builder_tools_refuses_missing_tools_instead_of_skipping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            build_image.shutil,
            "which",
            lambda name: (
                None if name in {"zstd", "mcopy", "systemd-sysusers"} else f"/usr/bin/{name}"
            ),
        )
        with pytest.raises(build_image.ImageBuildError) as exc_info:
            build_image.verify_builder_tools()
        msg = str(exc_info.value)
        for missing in ("zstd", "mcopy", "systemd-sysusers"):
            assert missing in msg

    def test_bootstrap_root_extracts_essential_and_runs_sysusers_before_dpkg_unpack(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        deb_a = tmp_path / "base-files_13.8_amd64.deb"
        deb_b = tmp_path / "caddy_2.6.2-10_amd64.deb"
        deb_a.write_bytes(b"a")
        deb_b.write_bytes(b"b")

        calls: list[list[str]] = []
        policy_seen_during_dpkg: list[bool] = []

        def fake_runner(cmd: list[str], **_kwargs: Any) -> None:
            calls.append(list(cmd))
            if cmd[0] in {"dpkg", "chroot"}:
                policy_seen_during_dpkg.append((root / "usr" / "sbin" / "policy-rc.d").is_file())

        build_image.bootstrap_root_from_debs(
            root,
            [deb_a, deb_b],
            repo_root=_ROOT,
            runner=fake_runner,
        )
        # Usrmerge symlinks created before package extraction.
        assert (root / "bin").is_symlink() and os.readlink(root / "bin") == "usr/bin"
        assert (root / "sbin").is_symlink() and os.readlink(root / "sbin") == "usr/sbin"
        assert (root / "lib").is_symlink() and os.readlink(root / "lib") == "usr/lib"

        # Ordering: dpkg-deb -x bootstrap AND systemd-sysusers MUST precede dpkg --unpack.
        cmd_heads = [c[0] for c in calls]
        assert "systemd-sysusers" in cmd_heads
        assert "dpkg-deb" in cmd_heads
        assert "dpkg" in cmd_heads
        assert cmd_heads.index("dpkg-deb") < cmd_heads.index("systemd-sysusers")
        assert cmd_heads.index("systemd-sysusers") < cmd_heads.index("dpkg")
        assert any(c[:3] == ["chroot", str(root), "dpkg"] for c in calls)
        assert policy_seen_during_dpkg and all(policy_seen_during_dpkg)
        assert not (root / "usr" / "sbin" / "policy-rc.d").exists()

    def test_bootstrap_tells_maintainer_scripts_that_they_run_in_a_chroot(
        self, tmp_path: Path
    ) -> None:
        """raspi-firmware skips its mount check only in a chroot, unseen without /proc."""
        root = tmp_path / "root"
        root.mkdir()
        deb = tmp_path / "raspi-firmware_1_all.deb"
        deb.write_bytes(b"a")
        answers: list[int] = []

        def fake_runner(cmd: list[str], **kwargs: Any) -> None:
            if cmd[0] == "chroot" and "--configure" in cmd:
                first_dir = kwargs["env"]["PATH"].split(":")[0]
                shim = root / first_dir.lstrip("/") / "ischroot"
                answers.append(subprocess.run([str(shim)], check=False).returncode)

        build_image.bootstrap_root_from_debs(root, [deb], repo_root=_ROOT, runner=fake_runner)
        assert answers == [0]
        assert not list(root.rglob("ischroot"))

    def test_bootstrap_seeds_debian_static_groups_before_sysusers_runs(
        self, tmp_path: Path
    ) -> None:
        """L1: sudo/audio/adm must keep Debian static GIDs (27/29/4), not dynamic 999/998/997."""
        root = tmp_path / "root-sysu"
        root.mkdir()
        deb_a = tmp_path / "base-passwd_3.6_amd64.deb"
        deb_a.write_bytes(b"a")

        group_before_sysusers: list[str] = []

        def fake_runner(cmd: list[str], **_kwargs: Any) -> None:
            if cmd[0] == "systemd-sysusers":
                group_before_sysusers.append((root / "etc" / "group").read_text(encoding="utf-8"))
                if shutil.which("systemd-sysusers"):
                    subprocess.run(cmd, check=True)

        build_image.bootstrap_root_from_debs(root, [deb_a], repo_root=_ROOT, runner=fake_runner)
        assert len(group_before_sysusers) == 1
        gids = build_image._parse_group_gids(root / "etc" / "group")
        assert gids.get("adm") == 4, gids
        assert gids.get("sudo") == 27, gids
        assert gids.get("audio") == 29, gids
        if shutil.which("systemd-sysusers"):
            assert gids.get("silvasonic") == 450, gids
            assert gids.get("caddy") == 451, gids
            assert gids.get("systemd-timesync") == 452, gids
            assert gids.get("systemd-journal") == 453, gids
            assert gids.get("station") == 1000, gids

    def test_image_manifest_records_arch_platform_release_sizes_and_hashes(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        boot_img = out_dir / "boot.img"
        root_img = out_dir / "root.img"
        boot_img.write_bytes(b"B" * 4096)
        root_img.write_bytes(b"R" * 8192)
        lock_path = _DEPLOY_IMAGE / "packages.lock"

        manifest_path = build_image.write_image_manifest(
            out_dir,
            arch="arm64",
            release_id="0.9.5+deadbeef",
            boot_img=boot_img,
            root_img=root_img,
            lock_path=lock_path,
            package_count=42,
            built_at="2026-12-23T00:00:00Z",
        )
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["arch"] == "arm64"
        assert data["platform"] == "rpi5-arm64"
        assert data["release_id"] == "0.9.5+deadbeef"
        assert data["boot"]["size_bytes"] == 4096
        assert data["boot"]["sha256"] == hashlib.sha256(b"B" * 4096).hexdigest()
        assert data["root"]["size_bytes"] == 8192
        assert data["root"]["sha256"] == hashlib.sha256(b"R" * 8192).hexdigest()
        assert data["package_count"] == 42


# ---------------------------------------------------------------------------
# R2: Package list, lock diff/update, two-archive allow-list, GPG, offline cache
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR2PackagesLockAndArchives:
    def test_package_list_includes_required_host_deps_and_excludes_forbidden(self) -> None:
        arm64_pkgs = build_image.load_package_list(_DEPLOY_IMAGE / "packages.txt", "arm64")
        amd64_pkgs = build_image.load_package_list(_DEPLOY_IMAGE / "packages.txt", "amd64")

        for required in (
            "systemd",
            "network-manager",
            "openssh-server",
            "caddy",
            "libasound2t64",
            "libflac14",
            "libsoxr0",
            "zstd",
            "openssl",
            "iw",
            "python3",
            "rclone",
        ):
            assert required in arm64_pkgs, f"missing common package {required}"
            assert required in amd64_pkgs, f"missing common package {required}"

        assert "linux-image-rpi-2712" in arm64_pkgs
        assert "raspi-firmware" in arm64_pkgs
        assert "rpi-eeprom" in arm64_pkgs
        assert "linux-image-amd64" in amd64_pkgs
        assert "rpi-eeprom" not in amd64_pkgs

        for forbidden in build_image.FORBIDDEN_PACKAGES:
            assert forbidden not in arm64_pkgs, f"forbidden package in arm64 list: {forbidden}"
            assert forbidden not in amd64_pkgs, f"forbidden package in amd64 list: {forbidden}"

    def test_lock_diff_fails_and_prints_changes_while_update_flag_writes_new_lock(
        self, tmp_path: Path
    ) -> None:
        lock_path = tmp_path / "packages.lock"
        pkg_a_v1 = build_image.LockedPackage(
            name="caddy",
            version="2.6.2-10",
            arch="amd64",
            archive="debian",
            filename="pool/main/c/caddy/caddy_2.6.2-10_amd64.deb",
            size=1000,
            sha256="a" * 64,
        )
        pkg_b = build_image.LockedPackage(
            name="zstd",
            version="1.5.7+dfsg-1",
            arch="amd64",
            archive="debian",
            filename="pool/main/libz/libzstd/zstd_1.5.7+dfsg-1_amd64.deb",
            size=2000,
            sha256="b" * 64,
        )
        pkg_a_v2 = build_image.LockedPackage(
            name="caddy",
            version="2.6.2-11",
            arch="amd64",
            archive="debian",
            filename="pool/main/c/caddy/caddy_2.6.2-11_amd64.deb",
            size=1024,
            sha256="c" * 64,
        )
        pkg_c = build_image.LockedPackage(
            name="iw",
            version="6.9-1",
            arch="amd64",
            archive="debian",
            filename="pool/main/i/iw/iw_6.9-1_amd64.deb",
            size=500,
            sha256="d" * 64,
        )

        # Write initial lock with --update-lock.
        build_image.enforce_or_update_lock(
            lock_path,
            arch="amd64",
            requested=("caddy", "zstd"),
            resolved=(pkg_a_v1, pkg_b),
            update_lock=True,
        )
        # Identical resolved set passes without --update-lock.
        build_image.enforce_or_update_lock(
            lock_path,
            arch="amd64",
            requested=("caddy", "zstd"),
            resolved=(pkg_a_v1, pkg_b),
            update_lock=False,
        )

        # Drift (changed version, removed package, added package) MUST fail and print diff.
        with pytest.raises(build_image.ImageBuildError) as exc_info:
            build_image.enforce_or_update_lock(
                lock_path,
                arch="amd64",
                requested=("caddy", "iw"),
                resolved=(pkg_a_v2, pkg_c),
                update_lock=False,
            )
        msg = str(exc_info.value)
        assert "caddy" in msg and "2.6.2-10" in msg and "2.6.2-11" in msg
        assert "zstd" in msg
        assert "iw" in msg

        # --update-lock writes the new lock, and subsequent check passes.
        build_image.enforce_or_update_lock(
            lock_path,
            arch="amd64",
            requested=("caddy", "iw"),
            resolved=(pkg_a_v2, pkg_c),
            update_lock=True,
        )
        build_image.enforce_or_update_lock(
            lock_path,
            arch="amd64",
            requested=("caddy", "iw"),
            resolved=(pkg_a_v2, pkg_c),
            update_lock=False,
        )

    def test_only_two_adr_archives_are_allowed(self) -> None:
        assert set(build_image.ALLOWED_ARCHIVE_HOSTS) == {
            "deb.debian.org",
            "archive.raspberrypi.com",
        }
        assert (
            build_image.validate_archive_url("https://deb.debian.org/debian/dists/trixie/InRelease")
            == "deb.debian.org"
        )
        assert (
            build_image.validate_archive_url(
                "https://archive.raspberrypi.com/debian/dists/trixie/InRelease"
            )
            == "archive.raspberrypi.com"
        )
        for bad_url in (
            "https://example.com/debian/dists/trixie/InRelease",
            "https://security.debian.org/debian-security/dists/trixie-security/InRelease",
            "http://deb.debian.org/debian/dists/trixie/InRelease",
            "file:///etc/passwd",
        ):
            with pytest.raises(build_image.ImageBuildError):
                build_image.validate_archive_url(bad_url)

    def test_redirect_handler_refuses_disallowed_hosts_and_https_downgrades(self) -> None:
        handler = build_image._AllowlistedRedirectHandler()
        orig_req = urllib.request.Request("https://deb.debian.org/debian/dists/trixie/InRelease")

        # Redirect to another host MUST be refused (L2).
        with pytest.raises(build_image.ImageBuildError):
            handler.redirect_request(
                orig_req,
                None,
                302,
                "Found",
                {},
                "https://mirror.example.invalid/debian/dists/trixie/InRelease",
            )

        # Redirect downgrading HTTPS -> HTTP MUST be refused (L2).
        with pytest.raises(build_image.ImageBuildError):
            handler.redirect_request(
                orig_req,
                None,
                301,
                "Moved",
                {},
                "http://deb.debian.org/debian/dists/trixie/InRelease",
            )

        # Redirect staying within allowed HTTPS hosts succeeds.
        redirected = handler.redirect_request(
            orig_req,
            None,
            302,
            "Found",
            {},
            "https://deb.debian.org/debian/dists/trixie/Release",
        )
        assert redirected is not None
        assert redirected.full_url == "https://deb.debian.org/debian/dists/trixie/Release"

    def test_debian_keyring_is_committed_and_holds_debians_trixie_keys(self) -> None:
        """L5: the trust anchor lies in the repository and is not looked for anywhere else."""
        assert build_image.DEFAULT_DEBIAN_KEYRING.is_file()
        gpg = shutil.which("gpg")
        if gpg is None:
            pytest.skip("gpg not on PATH")
        proc = subprocess.run(
            [gpg, "--show-keys", "--with-colons", str(build_image.DEFAULT_DEBIAN_KEYRING)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"gpg cannot run here: {proc.stderr.strip()}")
        fingerprints = {
            line.split(":")[9] for line in proc.stdout.splitlines() if line.startswith("fpr:")
        }
        assert {
            "04B54C3CDCA79751B16BC6B5225629DF75B188BD",
            "5E04A1E3223A19A20706E20F9904613D4CCE68C6",
            "41587F7DB8C774BCCF131416762F67A0B2C39DE4",
        } <= fingerprints

    def test_rpi_keyring_is_committed_and_holds_the_archive_signing_key(self) -> None:
        """The Raspberry Pi archive's one key, by the fingerprint its archive publishes."""
        gpg = shutil.which("gpg")
        if gpg is None:
            pytest.skip("gpg is not installed")
        listing = subprocess.run(
            [gpg, "--show-keys", "--with-colons", str(build_image.DEFAULT_RPI_KEYRING)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        primary = [
            listing[n + 1].split(":")[9]
            for n, line in enumerate(listing)
            if line.startswith("pub:")
        ]
        assert primary == ["CF8A1AF502A2AA2D763BAE7E82B129927FA3303E"]

    def test_slot_keyring_is_a_public_certificate(self) -> None:
        """The committed trust anchor of slot bundles is one certificate and no key."""
        text = build_image.DEFAULT_SLOT_KEYRING.read_text(encoding="utf-8")
        assert text.count("-----BEGIN CERTIFICATE-----") == 1
        assert "PRIVATE KEY" not in text

    def test_mirror_serves_only_files_whose_digest_is_already_known(self, tmp_path: Path) -> None:
        """Signed metadata comes from the archive itself; a bad or silent mirror is passed over."""
        good, evil = b"the real file", b"something else"
        origin = "https://deb.debian.org/debian/pool/a.deb"
        mirrored = "http://mirror.example/debian/pool/a.deb"
        calls: list[str] = []
        answers: dict[str, bytes] = {origin: good, mirrored: good}

        def opener(url: str) -> bytes:
            calls.append(url)
            return answers.get(url, good)

        def fetch(cache: str, url: str, sha: str | None) -> bytes:
            fetcher = build_image.ArchiveFetcher(
                tmp_path / cache,
                url_opener=opener,
                debian_mirror="http://mirror.example/debian/",
                log=lambda _line: None,
            )
            data, _ = fetcher.fetch_bytes(url, cache_rel=Path("f"), expected_sha256=sha)
            return bytes(data)

        sha = hashlib.sha256(good).hexdigest()
        assert fetch("a", origin, sha) == good
        assert calls == [mirrored]

        calls.clear()
        answers[mirrored] = evil
        assert fetch("b", origin, sha) == good
        assert calls == [mirrored, origin]

        calls.clear()
        inrelease = "https://deb.debian.org/debian/dists/trixie/InRelease"
        fetch("c", inrelease, None)
        security = "https://deb.debian.org/debian-security/pool/updates/b.deb"
        fetch("d", security, sha)
        assert calls == [inrelease, security]

    def test_update_lock_writes_the_lock_and_builds_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """L6: an image is never built from a lock nobody has committed."""
        pkg = build_image.LockedPackage(
            name="zstd",
            version="1",
            arch="amd64",
            archive="debian",
            filename="pool/z.deb",
            size=1,
            sha256="0" * 64,
        )
        lock = tmp_path / "packages.lock"
        monkeypatch.setattr(build_image, "DEFAULT_LOCK_FILE", lock)
        monkeypatch.setattr(build_image, "resolve_packages_from_archives", lambda *_a, **_k: (pkg,))

        def forbidden(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("--update-lock must not download packages or start a container")

        monkeypatch.setattr(build_image.ArchiveFetcher, "fetch_package_deb", forbidden)
        monkeypatch.setattr(build_image, "detect_container_runtime", forbidden)
        assert build_image.main(["--arch", "amd64", "--update-lock"]) == 0
        assert json.loads(lock.read_text())["architectures"]["amd64"]["packages"]
        assert "commit" in capsys.readouterr().out

    def test_online_mode_refetches_inrelease_and_rejects_expired_valid_until(
        self, tmp_path: Path
    ) -> None:
        """M2: online mode never serves stale cached InRelease; expired Valid-Until fails."""
        cache_dir = tmp_path / "cache"
        stale_path = cache_dir / "lists" / "debian" / "trixie" / "InRelease"
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_bytes(b"STALE-INRELEASE")

        calls: list[str] = []

        def fresh_opener(url: str) -> bytes:
            calls.append(url)
            return b"FRESH-INRELEASE"

        fetcher_online = build_image.ArchiveFetcher(
            cache_dir, offline=False, url_opener=fresh_opener, log=lambda _m: None
        )
        data, from_cache = fetcher_online.fetch_bytes(
            "https://deb.debian.org/debian/dists/trixie/InRelease",
            cache_rel=Path("lists/debian/trixie/InRelease"),
            expected_sha256=None,
        )
        assert from_cache is False
        assert data == b"FRESH-INRELEASE"
        assert len(calls) == 1

        # Offline mode MUST reuse the cached InRelease with zero network calls.
        fetcher_offline = build_image.ArchiveFetcher(
            cache_dir,
            offline=True,
            url_opener=lambda u: (_ for _ in ()).throw(AssertionError(f"network call {u}")),
            log=lambda _m: None,
        )
        data_off, from_cache_off = fetcher_offline.fetch_bytes(
            "https://deb.debian.org/debian/dists/trixie/InRelease",
            cache_rel=Path("lists/debian/trixie/InRelease"),
            expected_sha256=None,
        )
        assert from_cache_off is True
        assert data_off == b"FRESH-INRELEASE"

        # Valid-Until check rejects expired InRelease in online mode, allows in offline mode.
        now = dt.datetime(2026, 12, 23, 0, 0, tzinfo=dt.UTC)
        expired_release = "Suite: trixie\nValid-Until: Mon, 01 Jan 2024 00:00:00 UTC\n"
        with pytest.raises(build_image.ImageBuildError, match=r"expired|Valid-Until"):
            build_image.check_inrelease_valid_until(expired_release, now=now, allow_expired=False)
        build_image.check_inrelease_valid_until(expired_release, now=now, allow_expired=True)

        valid_release = "Suite: trixie\nValid-Until: Thu, 31 Dec 2026 00:00:00 UTC\n"
        build_image.check_inrelease_valid_until(valid_release, now=now, allow_expired=False)

    def test_resolver_picks_highest_debian_version_and_fails_on_unsatisfied_depends(self) -> None:
        """L6: highest Debian version wins regardless of order; unsatisfied Depends fails."""
        assert build_image.compare_debian_versions("2.6.2-11", "2.6.2-10") > 0
        assert build_image.compare_debian_versions("1:1.0-1", "2.0-1") > 0
        assert build_image.compare_debian_versions("2.0~rc1-1", "2.0-1") < 0

        # Newer version listed BEFORE older version -> newer MUST win.
        newer_first_index = (
            "Package: caddy\n"
            "Version: 2.6.2-11\n"
            "Architecture: amd64\n"
            "Filename: pool/main/c/caddy/caddy_2.6.2-11_amd64.deb\n"
            "Size: 300\n"
            f"SHA256: {'a' * 64}\n\n"
            "Package: caddy\n"
            "Version: 2.6.2-10\n"
            "Architecture: amd64\n"
            "Filename: pool/main/c/caddy/caddy_2.6.2-10_amd64.deb\n"
            "Size: 290\n"
            f"SHA256: {'b' * 64}\n\n"
        )
        entries = build_image.parse_packages_index(newer_first_index, archive="debian")
        resolved = build_image.resolve_packages_from_indices(
            entries, ("caddy",), include_essential=False
        )
        assert [(p.name, p.version) for p in resolved] == [("caddy", "2.6.2-11")]

        # Unresolvable or version-mismatched dependency MUST raise ImageBuildError.
        unsat_index = (
            "Package: libfoo\n"
            "Version: 1.0-1\n"
            "Architecture: amd64\n"
            "Filename: pool/main/l/libfoo/libfoo_1.0-1_amd64.deb\n"
            "Size: 100\n"
            f"SHA256: {'c' * 64}\n\n"
            "Package: app\n"
            "Version: 1.0-1\n"
            "Architecture: amd64\n"
            "Depends: libfoo (>= 2.0)\n"
            "Filename: pool/main/a/app/app_1.0-1_amd64.deb\n"
            "Size: 100\n"
            f"SHA256: {'d' * 64}\n\n"
        )
        unsat_entries = build_image.parse_packages_index(unsat_index, archive="debian")
        with pytest.raises(build_image.ImageBuildError, match="libfoo"):
            build_image.resolve_packages_from_indices(
                unsat_entries, ("app",), include_essential=False
            )

    def test_gpgv_signature_verification_accepts_valid_and_rejects_tampered_or_foreign(
        self, tmp_path: Path
    ) -> None:
        if shutil.which("gpg") is None or shutil.which("gpgv") is None:
            pytest.skip("gpg/gpgv not installed on host")

        keyring = tmp_path / "archive.gpg"
        other_keyring = tmp_path / "other.gpg"
        # gpg-agent Unix sockets have a 108-byte sun_path limit; keep GNUPGHOME short under .tmp/.
        short_base = _ROOT / ".tmp"
        short_base.mkdir(exist_ok=True)
        with (
            tempfile.TemporaryDirectory(prefix="g1_", dir=short_base) as d1,
            tempfile.TemporaryDirectory(prefix="g2_", dir=short_base) as d2,
        ):
            good_home = Path(d1)
            other_home = Path(d2)
            _generate_ephemeral_gpg_key(good_home, keyring)
            _generate_ephemeral_gpg_key(other_home, other_keyring)

            pkg_payload = b"Package: caddy\nVersion: 2.6.2-10\n"
            pkg_sha = hashlib.sha256(pkg_payload).hexdigest()
            release_body = (
                "Suite: trixie\n"
                "Codename: trixie\n"
                "SHA256:\n"
                f" {pkg_sha} {len(pkg_payload)} main/binary-amd64/Packages\n"
            )
            signed = _clearsign_text(good_home, release_body)
            inrelease = tmp_path / "InRelease"
            inrelease.write_bytes(signed)

            # Valid signature passes and returns the exact SHA256 index entry.
            verified = build_image.verify_inrelease_signature(inrelease, keyring)
            entries = build_image.parse_inrelease_sha256(verified)
            assert entries["main/binary-amd64/Packages"] == (pkg_sha, len(pkg_payload))

            # Tampered content fails verification.
            tampered = tmp_path / "InRelease.tampered"
            tampered.write_bytes(signed.replace(b"trixie", b"evilxx", 1))
            with pytest.raises(build_image.ImageBuildError, match="signature"):
                build_image.verify_inrelease_signature(tampered, keyring)

            # Foreign key fails verification.
            with pytest.raises(build_image.ImageBuildError, match="signature"):
                build_image.verify_inrelease_signature(inrelease, other_keyring)

            # Unsigned file fails verification.
            unsigned = tmp_path / "InRelease.unsigned"
            unsigned.write_text(release_body, encoding="utf-8")
            with pytest.raises(build_image.ImageBuildError, match="signature"):
                build_image.verify_inrelease_signature(unsigned, keyring)

            # End-to-end signed InRelease + Packages.xz -> dependency closure resolution.
            pkg_stanzas = (
                "Package: base-files\n"
                "Version: 13.8\n"
                "Architecture: amd64\n"
                "Essential: yes\n"
                "Filename: pool/main/b/base-files/base-files_13.8_amd64.deb\n"
                "Size: 100\n"
                f"SHA256: {'1' * 64}\n\n"
                "Package: libdep0\n"
                "Version: 1.0-1\n"
                "Architecture: amd64\n"
                "Filename: pool/main/l/libdep0/libdep0_1.0-1_amd64.deb\n"
                "Size: 200\n"
                f"SHA256: {'2' * 64}\n\n"
                "Package: caddy\n"
                "Version: 2.6.2-10\n"
                "Architecture: amd64\n"
                "Depends: libdep0 (>= 1.0)\n"
                "Filename: pool/main/c/caddy/caddy_2.6.2-10_amd64.deb\n"
                "Size: 300\n"
                f"SHA256: {'3' * 64}\n\n"
            ).encode()
            pkg_xz = lzma.compress(pkg_stanzas)
            pkg_xz_sha = hashlib.sha256(pkg_xz).hexdigest()
            empty_xz = lzma.compress(b"")
            empty_xz_sha = hashlib.sha256(empty_xz).hexdigest()
            rel_body = (
                "Suite: trixie\n"
                "SHA256:\n"
                f" {pkg_xz_sha} {len(pkg_xz)} main/binary-amd64/Packages.xz\n"
                f" {empty_xz_sha} {len(empty_xz)} non-free-firmware/binary-amd64/Packages.xz\n"
            )
            signed_rel = _clearsign_text(good_home, rel_body)

            def fake_archive_opener(url: str) -> bytes:
                if url.endswith("/InRelease"):
                    return signed_rel
                if url.endswith("/main/binary-amd64/Packages.xz"):
                    return pkg_xz
                if url.endswith("/non-free-firmware/binary-amd64/Packages.xz"):
                    return empty_xz
                raise AssertionError(f"unexpected url: {url}")

            logs: list[str] = []
            fetcher = build_image.ArchiveFetcher(
                tmp_path / "idx-cache",
                offline=False,
                url_opener=fake_archive_opener,
                log=logs.append,
            )
            resolved = build_image.resolve_packages_from_archives(
                fetcher,
                arch="amd64",
                requested=("caddy",),
                keyrings={"debian": keyring},
            )
            assert [p.name for p in resolved] == ["base-files", "caddy", "libdep0"]
            assert all(d.host == "deb.debian.org" for d in fetcher.downloads)

    def test_downloads_log_host_and_size_and_second_build_works_offline(
        self, tmp_path: Path
    ) -> None:
        payload = b"fake-deb-contents-for-offline-cache-test"
        sha = hashlib.sha256(payload).hexdigest()
        pkg = build_image.LockedPackage(
            name="zstd",
            version="1.5.7+dfsg-1",
            arch="amd64",
            archive="debian",
            filename="pool/main/libz/libzstd/zstd_1.5.7+dfsg-1_amd64.deb",
            size=len(payload),
            sha256=sha,
        )
        expected_url = (
            "https://deb.debian.org/debian/pool/main/libz/libzstd/zstd_1.5.7+dfsg-1_amd64.deb"
        )

        calls: list[str] = []
        logs: list[str] = []

        def fake_opener(url: str) -> bytes:
            calls.append(url)
            assert url == expected_url
            return payload

        cache_dir = tmp_path / "cache"
        fetcher_online = build_image.ArchiveFetcher(
            cache_dir, offline=False, url_opener=fake_opener, log=logs.append
        )
        deb_path = fetcher_online.fetch_package_deb(pkg)
        assert deb_path.is_file()
        assert deb_path.read_bytes() == payload
        assert calls == [expected_url]
        assert len(fetcher_online.downloads) == 1
        assert fetcher_online.downloads[0].host == "deb.debian.org"
        assert fetcher_online.downloads[0].size_bytes == len(payload)
        assert any("deb.debian.org" in line and str(len(payload)) in line for line in logs)

        # Second build with filled cache MUST work offline with zero network calls.
        def forbidden_opener(url: str) -> bytes:
            raise AssertionError(f"unexpected network access in offline mode: {url}")

        fetcher_offline = build_image.ArchiveFetcher(
            cache_dir, offline=True, url_opener=forbidden_opener, log=logs.append
        )
        deb_path_2 = fetcher_offline.fetch_package_deb(pkg)
        assert deb_path_2 == deb_path
        assert fetcher_offline.downloads == []


# ---------------------------------------------------------------------------
# R3: Architecture parameter (`arm64` vs `amd64`), one short list in code & docs
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR3ArchitectureProfiles:
    def test_arm64_and_amd64_profiles_match_short_doc_table(self) -> None:
        assert set(build_image.ARCH_PROFILES) == {"arm64", "amd64"}
        arm64 = build_image.ARCH_PROFILES["arm64"]
        amd64 = build_image.ARCH_PROFILES["amd64"]

        assert arm64.platform == "rpi5-arm64"
        assert arm64.archives == ("debian", "raspberrypi")
        assert arm64.boot_kind == "rpi5"
        assert "linux-image-rpi-2712" in arm64.extra_packages
        assert "raspi-firmware" in arm64.extra_packages

        assert amd64.platform == "vm-amd64"
        assert amd64.archives == ("debian",)
        assert amd64.boot_kind == "vm-debian"
        assert "linux-image-amd64" in amd64.extra_packages

        # Documentation mirrors the exact two profiles and their differing packages/archives.
        readme = (_DEPLOY_IMAGE / "README.md").read_text(encoding="utf-8")
        for token in (
            "rpi5-arm64",
            "vm-amd64",
            "linux-image-rpi-2712",
            "raspi-firmware",
            "rpi-eeprom",
            "linux-image-amd64",
            "archive.raspberrypi.com",
            "deb.debian.org",
        ):
            assert token in readme, f"deploy/image/README.md missing arch token {token!r}"


# ---------------------------------------------------------------------------
# R4: Single-source-of-truth persistence table vs ADR-0044 §5.2 & §5.3
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR4PersistenceTableAndDerivation:
    @staticmethod
    def _compare_persistence_with_adr(
        entries: tuple[build_image.PersistenceEntry, ...],
        adr_text: str,
    ) -> list[str]:
        """Compare persistence table row by row against ADR-0044 §5.2 and §5.3 (M2)."""
        errors: list[str] = []
        s52_rows = _parse_markdown_table(adr_text, "**The directories of `data`.**")
        s53_rows = _parse_markdown_table(
            adr_text, "The list of what persists is the table below, and it is closed"
        )
        if len(s52_rows) != 4:
            errors.append(f"expected 4 rows in ADR §5.2, found {len(s52_rows)}")

        by_data_rel = {e.data_rel.rstrip("/"): e for e in entries if e.data_rel}
        entries_by_item: dict[str, list[build_image.PersistenceEntry]] = {}
        for entry in entries:
            entries_by_item.setdefault(entry.adr_item, []).append(entry)

        # 1. Verify every row of §5.2 ("The directories of data"): directory, owner, mode, target.
        for row in s52_rows:
            dir_name = row[0].strip("`/ ")
            owner_col = row[1]
            seen_at_col = row[2]
            if dir_name == "host":
                if not any(rel.startswith("host/") for rel in by_data_rel):
                    errors.append("§5.2 host/ has no entries in persistence.tsv")
                continue
            entry = by_data_rel.get(dir_name)
            if entry is None:
                errors.append(f"§5.2 directory {dir_name!r} missing from persistence.tsv")
                continue
            if "450" in owner_col:
                if entry.owner != "silvasonic" or build_image.FIXED_UIDS[entry.owner] != 450:
                    errors.append(
                        f"§5.2 {dir_name}: expected owner silvasonic (450), got {entry.owner}"
                    )
            elif owner_col.startswith("root") and entry.owner != "root":
                errors.append(f"§5.2 {dir_name}: expected owner root, got {entry.owner}")
            mode_match = re.search(r"`(0[0-7]{3})`", owner_col)
            if mode_match:
                expected_mode = int(mode_match.group(1), 8)
                if entry.mode != expected_mode:
                    errors.append(
                        f"§5.2 {dir_name}: expected mode {oct(expected_mode)}, got {entry.mode}"
                    )
            if "not bound" in seen_at_col:
                if entry.kind != "data_only" or entry.target_path != "":
                    errors.append(
                        f"§5.2 {dir_name}: must be data_only and unbound, got {entry.kind}"
                    )
            else:
                target_match = re.search(r"`(/[^`]+)`", seen_at_col)
                if target_match and (
                    entry.kind != "bind" or entry.target_path != target_match.group(1)
                ):
                    errors.append(
                        f"§5.2 {dir_name}: expected bind at {target_match.group(1)!r}, "
                        f"got {entry.kind} at {entry.target_path!r}"
                    )

        # 2. Verify every row of §5.3: title, data paths, bind kind, and exact bind target path.
        for row in s53_rows:
            item_name, today_col, image_col = row[0], row[1], row[2]
            matched = entries_by_item.get(item_name)
            if not matched:
                errors.append(f"§5.3 row missing: {item_name!r}")
                continue
            adr_data_paths = {
                p.rstrip("/")
                for p in re.findall(r"`((?:host|identity)/[A-Za-z0-9_./-]+|identity/)`", image_col)
            }
            table_data_paths = {e.data_rel.rstrip("/") for e in matched if e.data_rel}
            if adr_data_paths != table_data_paths:
                errors.append(
                    f"§5.3 {item_name!r}: data paths {sorted(adr_data_paths)} "
                    f"!= {sorted(table_data_paths)}"
                )

            # Determine expected bind targets directly from the ADR row wording.
            explicit_bound_at = re.findall(r"bound at `(/[^`]+)`", image_col)
            table_binds = [e for e in matched if e.kind == "bind"]
            if explicit_bound_at:
                got_targets = sorted(e.target_path for e in table_binds)
                if got_targets != sorted(explicit_bound_at):
                    errors.append(
                        f"§5.3 {item_name!r}: expected bind targets {sorted(explicit_bound_at)}, "
                        f"got {got_targets}"
                    )
            elif "bound at that path" in image_col or re.search(r",\s*bound\b", image_col):
                today_paths = sorted(p.rstrip("/*") for p in re.findall(r"`(/[^`]+)`", today_col))
                got_targets = sorted(e.target_path for e in table_binds)
                if got_targets != today_paths:
                    errors.append(
                        f"§5.3 {item_name!r}: expected bind targets {today_paths}, "
                        f"got {got_targets}"
                    )
            elif item_name == "`/etc/silvasonic/**`":
                if [(e.kind, e.target_path) for e in matched] != [("bind", "/etc/silvasonic")]:
                    errors.append(
                        f"§5.3 {item_name!r}: expected bind at /etc/silvasonic, got {matched}"
                    )
            elif table_binds:
                errors.append(f"§5.3 {item_name!r}: unexpected bind entries {table_binds}")

        # 3. Verify named account owners from §5.3.
        expected_owners = {
            "host/journal": ("root", "systemd-journal"),
            "host/timesync": ("systemd-timesync", "systemd-timesync"),
            "host/caddy": ("caddy", "caddy"),
        }
        for rel, (exp_owner, exp_group) in expected_owners.items():
            entry = by_data_rel.get(rel)
            if entry is None or (entry.owner, entry.group) != (exp_owner, exp_group):
                errors.append(
                    f"§5.3 {rel}: expected owner:group {exp_owner}:{exp_group}, got {entry}"
                )

        # 4. Closed table: no undocumented rows outside ADR §5.2, §5.3, and §6 (up2 R10).
        adr_items = {row[0] for row in s53_rows} | {
            "Data root (`silvasonic/`)",
            "Update state (`update/`)",
            "Update spool (`update-spool/`)",
        }
        extra = set(entries_by_item) - adr_items
        if extra:
            errors.append(f"undocumented persistence rows not in ADR-0044: {sorted(extra)}")
        return errors

    def test_persistence_table_matches_adr_0044_row_by_row(self) -> None:
        adr_text = _ADR_0044.read_text(encoding="utf-8")
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        assert self._compare_persistence_with_adr(entries, adr_text) == []

        # Negative controls (M2): wrong bind target, wrong data-root owner, bind -> data_only.
        wrong_target = tuple(
            dataclasses.replace(e, target_path="/var/log/journal-wrong")
            if e.data_rel == "host/journal"
            else e
            for e in entries
        )
        assert self._compare_persistence_with_adr(wrong_target, adr_text), (
            "missed wrong bind target"
        )

        wrong_owner = tuple(
            dataclasses.replace(e, owner="root", group="root") if e.data_rel == "silvasonic" else e
            for e in entries
        )
        assert self._compare_persistence_with_adr(wrong_owner, adr_text), "missed wrong owner"

        wrong_kind = tuple(
            dataclasses.replace(e, kind="data_only", target_path="")
            if e.data_rel == "host/caddy"
            else e
            for e in entries
        )
        assert self._compare_persistence_with_adr(wrong_kind, adr_text), "missed bind->data_only"

    def test_seeded_ssh_authorized_keys_path_is_searchable_by_station_user(
        self, tmp_path: Path
    ) -> None:
        """H1: sshd drops to user `station` (1000) before opening AuthorizedKeysFile."""
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        data_root = tmp_path / "data"
        build_image.seed_data_partition(data_root, entries)

        sshd_conf = (
            _DEPLOY_IMAGE / "rootfs" / "etc" / "ssh" / "sshd_config.d" / "50-silvasonic.conf"
        ).read_text(encoding="utf-8")
        match = re.search(r"^AuthorizedKeysFile\s+(\S+)", sshd_conf, re.MULTILINE)
        assert match is not None
        auth_dir_rel = match.group(1).removeprefix("/data/").removesuffix("/%u")

        # Every ancestor directory from data_root down to authorized_keys MUST have o+x (0o001).
        cur = data_root
        for part in Path(auth_dir_rel).parts:
            cur = cur / part
            assert cur.is_dir(), f"missing seeded SSH directory {cur}"
            mode = cur.stat().st_mode & 0o777
            assert mode & 0o001, (
                f"{cur} mode {oct(mode)} lacks other-execute (0o001); "
                "sshd cannot traverse to AuthorizedKeysFile as user station"
            )

    def test_binds_mount_dropins_and_seeding_are_derived_from_persistence_table(
        self, tmp_path: Path
    ) -> None:
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        bind_entries = [e for e in entries if e.kind == "bind"]
        assert len(bind_entries) == 9

        # 1. fstab binds match the exact set of bind entries and nothing else.
        fstab = build_image.render_fstab(entries)
        bind_lines = [
            line
            for line in fstab.splitlines()
            if line and not line.startswith("#") and " none bind," in line
        ]
        assert len(bind_lines) == len(bind_entries)
        for entry in bind_entries:
            assert f"/data/{entry.data_rel} {entry.target_path} none bind," in fstab

        # Any path NOT in the table (e.g. /var/lib/random-state) is NOT bound.
        assert "/var/lib/random-state" not in fstab

        # 2. Mount dependency drop-ins derive from mount_dep_units.
        dropins = build_image.render_mount_dropins(entries)
        assert "etc/systemd/system/NetworkManager.service.d/10-silvasonic-mounts.conf" in dropins
        nm_dropin = dropins["etc/systemd/system/NetworkManager.service.d/10-silvasonic-mounts.conf"]
        assert "/etc/NetworkManager/system-connections" in nm_dropin
        assert "/var/lib/NetworkManager" in nm_dropin
        assert "etc/systemd/system/caddy.service.d/10-silvasonic-mounts.conf" in dropins
        assert (
            "/var/lib/caddy"
            in dropins["etc/systemd/system/caddy.service.d/10-silvasonic-mounts.conf"]
        )
        assert "etc/systemd/system/ssh.service.d/10-silvasonic-mounts.conf" in dropins
        assert (
            "RequiresMountsFor=/data"
            in dropins["etc/systemd/system/ssh.service.d/10-silvasonic-mounts.conf"]
        )

        # 3. Seeding derives from the same table: data dirs + slot machine-id.
        data_root = tmp_path / "data"
        slot_root = tmp_path / "slot-root"
        slot_root.mkdir()
        build_image.seed_root_mountpoints(slot_root, entries)
        build_image.seed_data_partition(
            data_root,
            entries,
            machine_id="0123456789abcdef0123456789abcdef",
            hostname="station-01",
            wifi_country="DE",
        )
        for entry in bind_entries:
            assert (slot_root / entry.target_path.lstrip("/")).is_dir()
            assert list((slot_root / entry.target_path.lstrip("/")).iterdir()) == []
            assert (data_root / entry.data_rel).is_dir()
        assert (data_root / "update").is_dir()
        assert (data_root / "update").stat().st_mode & 0o777 == 0o700
        assert (data_root / "host" / "hostname").read_text(encoding="utf-8") == "station-01\n"
        assert (data_root / "host" / "wifi-country").read_text(encoding="utf-8") == "DE\n"

        # Seeded machine-id into slot root matches data/host/machine-id (Case 2 / A-23).
        build_image.seed_slot_machine_id(slot_root, data_root)
        assert (slot_root / "etc" / "machine-id").read_text(
            encoding="utf-8"
        ) == "0123456789abcdef0123456789abcdef\n"

        # Negative control: adding a custom bind entry to a modified table updates fstab & seeding.
        extra_entry = build_image.PersistenceEntry(
            adr_item="Synthetic test row",
            kind="bind",
            data_rel="host/synthetic",
            target_path="/var/lib/synthetic",
            owner="root",
            group="root",
            mode=0o755,
            mount_dep_units=("synthetic.service",),
            notes="test",
        )
        extended = (*entries, extra_entry)
        assert "/data/host/synthetic /var/lib/synthetic none bind," in build_image.render_fstab(
            extended
        )
        assert (
            "etc/systemd/system/synthetic.service.d/10-silvasonic-mounts.conf"
            in build_image.render_mount_dropins(extended)
        )


# ---------------------------------------------------------------------------
# R5: config.txt and cmdline-{a,b}.txt — boot partition N can only name root N
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR5BootConfigAndCmdlines:
    @pytest.mark.parametrize("arch", ["arm64", "amd64"])
    def test_boot_partition_n_can_only_name_root_n(self, tmp_path: Path, arch: str) -> None:
        boot_dir = tmp_path / f"boot-{arch}"
        build_image.stage_boot_tree(
            boot_dir, arch=arch, config_src=_DEPLOY_IMAGE / "boot" / "config.txt"
        )

        assert build_image.validate_boot_tree(boot_dir, arch=arch) == []
        assert not (boot_dir / "cmdline.txt").exists()

        config_text = (boot_dir / "config.txt").read_text(encoding="utf-8")
        for part_num, slot in ((3, "a"), (4, "b")):
            resolved = build_image.parse_config_txt_for_partition(config_text, part_num)
            assert resolved["cmdline"] == f"cmdline-{slot}.txt"
            cmdline = (boot_dir / resolved["cmdline"]).read_text(encoding="utf-8").strip()
            tokens = cmdline.split()
            assert f"root=PARTLABEL=root-{slot}" in tokens
            assert f"silvasonic.slot={slot}" in tokens
            other = "b" if slot == "a" else "a"
            assert f"root=PARTLABEL=root-{other}" not in tokens
            assert f"silvasonic.slot={other}" not in tokens
            for required in (
                "ro",
                "rootwait",
                "fsck.repair=yes",
                "panic=10",
                "watchdog.open_timeout=120",
                "cgroup_enable=memory",
            ):
                assert required in tokens, f"missing {required} in {resolved['cmdline']}"
            assert not any("ieee80211_regdom" in tok for tok in tokens)

    def test_seeded_boot_faults_are_caught(self, tmp_path: Path) -> None:
        def _fresh_boot(name: str) -> Path:
            d = tmp_path / name
            build_image.stage_boot_tree(
                d, arch="arm64", config_src=_DEPLOY_IMAGE / "boot" / "config.txt"
            )
            return d

        # Fault 1: boot partition 3 swapped to cmdline-b.txt
        d1 = _fresh_boot("swapped")
        cfg = (d1 / "config.txt").read_text(encoding="utf-8")
        (d1 / "config.txt").write_text(
            cfg.replace("cmdline-a.txt", "cmdline-b.txt"), encoding="utf-8"
        )
        assert build_image.validate_boot_tree(d1, arch="arm64")

        # Fault 2: cmdline-a.txt points at root-b
        d2 = _fresh_boot("wrong-root")
        cmd_a = (d2 / "cmdline-a.txt").read_text(encoding="utf-8")
        (d2 / "cmdline-a.txt").write_text(cmd_a.replace("root-a", "root-b"), encoding="utf-8")
        assert build_image.validate_boot_tree(d2, arch="arm64")

        # Fault 3: stray cmdline.txt present
        d3 = _fresh_boot("stray-cmdline")
        (d3 / "cmdline.txt").write_text("ro\n", encoding="utf-8")
        assert build_image.validate_boot_tree(d3, arch="arm64")

        # Fault 4: cmdline= placed in [all]
        d4 = _fresh_boot("all-cmdline")
        cfg4 = (d4 / "config.txt").read_text(encoding="utf-8")
        (d4 / "config.txt").write_text(
            cfg4.replace("[all]\n", "[all]\ncmdline=cmdline-a.txt\n"), encoding="utf-8"
        )
        assert build_image.validate_boot_tree(d4, arch="arm64")

        # Fault 5..7: missing panic=10, watchdog.open_timeout=120, or cgroup_enable=memory
        for token in ("panic=10", "watchdog.open_timeout=120", "cgroup_enable=memory"):
            d_tok = _fresh_boot(f"missing-{token}")
            txt = (d_tok / "cmdline-a.txt").read_text(encoding="utf-8")
            (d_tok / "cmdline-a.txt").write_text(txt.replace(token, ""), encoding="utf-8")
            assert build_image.validate_boot_tree(d_tok, arch="arm64"), token

        # Fault 8: Wi-Fi country leaked onto cmdline
        d_wifi = _fresh_boot("wifi-country")
        txt = (d_wifi / "cmdline-a.txt").read_text(encoding="utf-8").strip()
        (d_wifi / "cmdline-a.txt").write_text(
            f"{txt} cfg80211.ieee80211_regdom=DE\n", encoding="utf-8"
        )
        assert build_image.validate_boot_tree(d_wifi, arch="arm64")

    def test_pi5_boot_tree_requires_device_tree_overlays_kernel_and_initramfs(
        self, tmp_path: Path
    ) -> None:
        """L4: require_payload=True enforces Pi 5 DTB, overlays, kernel, and initramfs."""
        boot_dir = tmp_path / "boot-pi5"
        build_image.stage_boot_tree(
            boot_dir, arch="arm64", config_src=_DEPLOY_IMAGE / "boot" / "config.txt"
        )
        (boot_dir / "kernel_2712.img").write_bytes(b"kernel")
        (boot_dir / "initramfs_2712").write_bytes(b"initrd")

        # Missing bcm2712*.dtb and overlays/ MUST fail when require_payload=True.
        missing_dtb = build_image.validate_boot_tree(boot_dir, arch="arm64", require_payload=True)
        assert any("bcm2712" in v for v in missing_dtb), missing_dtb
        assert any("overlays" in v for v in missing_dtb), missing_dtb

        # Adding Pi 5 DTB and overlays/*.dtbo makes validation pass.
        (boot_dir / "bcm2712-rpi-5-b.dtb").write_bytes(b"dtb")
        (boot_dir / "overlays").mkdir()
        (boot_dir / "overlays" / "disable-bt.dtbo").write_bytes(b"dtbo")
        assert build_image.validate_boot_tree(boot_dir, arch="arm64", require_payload=True) == []


# ---------------------------------------------------------------------------
# R6: Static root checks on fabricated roots (masked/forbidden units, UIDs, etc.)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR6StaticRootChecks:
    def test_clean_fabricated_root_passes_all_static_checks(self, tmp_path: Path) -> None:
        root = _make_clean_fabricated_root(tmp_path)
        assert build_image.check_root_static(root, arch="arm64", check_fstab_generator=False) == []

    @pytest.mark.parametrize(
        "masked_unit",
        [
            "rpi-eeprom-update.service",
            "systemd-firstboot.service",
            "systemd-machine-id-commit.service",
            "systemd-sysusers.service",
            "systemd-update-done.service",
            "ldconfig.service",
            "systemd-hwdb-update.service",
            "apt-daily.timer",
            "caddy-api.service",
        ],
    )
    def test_unmasking_required_masked_unit_is_caught(
        self, tmp_path: Path, masked_unit: str
    ) -> None:
        root = _make_clean_fabricated_root(tmp_path)
        (root / "etc" / "systemd" / "system" / masked_unit).unlink()
        findings = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any(masked_unit in f for f in findings), findings

    def test_forbidden_cloud_init_podman_and_cron_are_caught(self, tmp_path: Path) -> None:
        # Cloud-init unit present
        r1 = _make_clean_fabricated_root(tmp_path / "c1")
        (r1 / "usr" / "lib" / "systemd" / "system" / "cloud-init.service").write_text(
            "[Unit]\n", encoding="utf-8"
        )
        f1 = build_image.check_root_static(r1, arch="arm64", check_fstab_generator=False)
        assert any("cloud-init" in f for f in f1), f1

        # Podman package installed in dpkg status
        r2 = _make_clean_fabricated_root(tmp_path / "c2")
        dpkg = r2 / "var" / "lib" / "dpkg" / "status"
        dpkg.write_text(
            dpkg.read_text(encoding="utf-8")
            + "Package: podman\nStatus: install ok installed\nVersion: 5.0\n\n",
            encoding="utf-8",
        )
        f2 = build_image.check_root_static(r2, arch="arm64", check_fstab_generator=False)
        assert any("podman" in f for f in f2), f2

        # Cron unit present
        r3 = _make_clean_fabricated_root(tmp_path / "c3")
        (r3 / "usr" / "lib" / "systemd" / "system" / "cron.service").write_text(
            "[Unit]\n", encoding="utf-8"
        )
        f3 = build_image.check_root_static(r3, arch="arm64", check_fstab_generator=False)
        assert any("cron" in f for f in f3), f3

    def test_wrong_fixed_uid_or_gid_is_caught(self, tmp_path: Path) -> None:
        root = _make_clean_fabricated_root(tmp_path)
        passwd = root / "etc" / "passwd"
        passwd.write_text(
            passwd.read_text(encoding="utf-8").replace("caddy:x:451:451:", "caddy:x:998:998:"),
            encoding="utf-8",
        )
        findings = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("caddy" in f and "451" in f for f in findings), findings

    def test_missing_enablement_link_is_caught(self, tmp_path: Path) -> None:
        root = _make_clean_fabricated_root(tmp_path)
        (
            root / "etc" / "systemd" / "system" / "multi-user.target.wants" / "silvasonic.target"
        ).unlink()
        findings = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("silvasonic.target" in f for f in findings), findings

    def test_wifi_country_oneshot_is_wanted_by_active_boot_target_not_passive(self) -> None:
        """M1: network-pre.target is passive; wifi-country must be wanted by an active target."""
        passive_wants = {
            "network-pre.target.wants",
            "network.target.wants",
            "time-sync.target.wants",
        }
        for unit, wants_dir in build_image.REQUIRED_ENABLED_UNITS.items():
            assert wants_dir not in passive_wants, (
                f"{unit} is enabled under passive target {wants_dir} and would never start"
            )

        unit_text = (
            _DEPLOY_IMAGE
            / "rootfs"
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-wifi-country.service"
        ).read_text(encoding="utf-8")
        assert "WantedBy=multi-user.target" in unit_text
        assert "Before=network-pre.target" in unit_text
        assert "NetworkManager.service" in unit_text

    def test_rootfs_helper_scripts_are_executable_and_static_check_catches_non_exec(
        self, tmp_path: Path
    ) -> None:
        """L3: helper scripts under usr/local/sbin must be executable in repo and built root."""
        sbin_dir = _DEPLOY_IMAGE / "rootfs" / "usr" / "local" / "sbin"
        scripts = sorted(p for p in sbin_dir.iterdir() if p.is_file())
        assert scripts
        for script in scripts:
            assert script.stat().st_mode & 0o111 == 0o111, f"{script} is not executable"

        root = _make_clean_fabricated_root(tmp_path)
        helper = root / "usr" / "local" / "sbin" / "silvasonic-set-hostname"
        helper.chmod(0o644)
        findings = build_image.check_root_static(root, arch="arm64", check_fstab_generator=False)
        assert any("silvasonic-set-hostname" in f for f in findings), findings


# ---------------------------------------------------------------------------
# R7: Image sizes (512 MiB boot, 12 GiB root partition, 6 GiB A-3 limit)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR7ImageSizes:
    def test_sizes_within_limits_pass_and_both_are_printed(self) -> None:
        lines: list[str] = []
        boot_bytes = 96 * 1024 * 1024
        root_bytes = 2 * 1024 * 1024 * 1024
        report = build_image.validate_image_sizes(boot_bytes, root_bytes, log=lines.append)
        assert report.boot_bytes == boot_bytes
        assert report.root_bytes == root_bytes
        joined = "\n".join(lines)
        assert "boot.img" in joined and "96.0 MiB" in joined
        assert "root.img" in joined and "2.00 GiB" in joined

    def test_root_above_a3_six_gib_limit_fails_even_below_12_gib_partition(self) -> None:
        lines: list[str] = []
        boot_bytes = 96 * 1024 * 1024
        root_bytes = 6 * 1024 * 1024 * 1024 + 1
        with pytest.raises(build_image.ImageBuildError, match=r"A-3|6\.00 GiB|6 GiB"):
            build_image.validate_image_sizes(boot_bytes, root_bytes, log=lines.append)
        # Both sizes MUST still be printed even when failing.
        joined = "\n".join(lines)
        assert "boot.img" in joined
        assert "root.img" in joined

    def test_boot_above_512_mib_partition_fails(self) -> None:
        lines: list[str] = []
        with pytest.raises(build_image.ImageBuildError, match=r"boot\.img|512"):
            build_image.validate_image_sizes(
                512 * 1024 * 1024 + 1, 1 * 1024 * 1024 * 1024, log=lines.append
            )
        assert any("boot.img" in line for line in lines)

    def test_build_ext4_above_a3_limit_still_prints_both_boot_and_root_sizes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: failing above 6 GiB in build_ext4_image prints both boot.img and root.img sizes."""
        root_dir = tmp_path / "root"
        root_dir.mkdir()
        monkeypatch.setattr(build_image, "_dir_size_bytes", lambda _d: 6 * build_image.GIB)
        lines: list[str] = []
        with pytest.raises(build_image.ImageBuildError, match=r"6\.00 GiB|A-3"):
            build_image.build_ext4_image(
                root_dir,
                tmp_path / "root.img",
                boot_bytes=96 * build_image.MIB,
                log=lines.append,
            )
        joined = "\n".join(lines)
        assert "boot.img" in joined and "96.0 MiB" in joined
        assert "root.img" in joined


# ---------------------------------------------------------------------------
# R8: fstab generator verification (wanted, not required, Before=local-fs.target)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR8FstabGenerator:
    def test_generator_verifies_wanted_not_required_and_ordered_before_local_fs(
        self, tmp_path: Path
    ) -> None:
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        fstab_path = tmp_path / "fstab"
        fstab_path.write_text(build_image.render_fstab(entries), encoding="utf-8")

        result = build_image.check_fstab_with_generator(
            fstab_path, entries, work_dir=tmp_path / "gen"
        )
        if not result.generator_available:
            assert result.skipped_reason is not None
            pytest.skip(result.skipped_reason)

        assert result.violations == (), result.violations
        assert len(result.checked_binds) == 9
        # Either `data.mount` was checked OR the sandbox read-only /sys skip is explicitly named.
        assert result.data_mount_checked or result.data_skipped_readonly_sys

    def test_seeded_fstab_faults_are_caught_by_generator(self, tmp_path: Path) -> None:
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        base_fstab = build_image.render_fstab(entries)

        # Probe generator availability first.
        probe_path = tmp_path / "probe-fstab"
        probe_path.write_text(base_fstab, encoding="utf-8")
        probe = build_image.check_fstab_with_generator(
            probe_path, entries, work_dir=tmp_path / "probe"
        )
        if not probe.generator_available:
            pytest.skip(probe.skipped_reason or "systemd-fstab-generator unavailable")

        # Fault 1: drop `nofail` from one bind -> generator puts it in local-fs.target.requires.
        no_nofail = base_fstab.replace(
            "/data/silvasonic /var/lib/silvasonic none bind,nofail,",
            "/data/silvasonic /var/lib/silvasonic none bind,",
            1,
        )
        p1 = tmp_path / "fstab-no-nofail"
        p1.write_text(no_nofail, encoding="utf-8")
        r1 = build_image.check_fstab_with_generator(p1, entries, work_dir=tmp_path / "gen1")
        assert r1.violations, "expected generator check to catch missing nofail"

        # Fault 2: drop `x-systemd.before=local-fs.target` from one bind -> missing Before=.
        no_before = base_fstab.replace(
            "/data/identity /etc/silvasonic none bind,nofail,x-systemd.before=local-fs.target,",
            "/data/identity /etc/silvasonic none bind,nofail,",
            1,
        )
        p2 = tmp_path / "fstab-no-before"
        p2.write_text(no_before, encoding="utf-8")
        r2 = build_image.check_fstab_with_generator(p2, entries, work_dir=tmp_path / "gen2")
        assert r2.violations, "expected generator check to catch missing x-systemd.before"

    def test_missing_generator_is_explicitly_named(self, tmp_path: Path) -> None:
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        fstab_path = tmp_path / "fstab"
        fstab_path.write_text(build_image.render_fstab(entries), encoding="utf-8")

        logs: list[str] = []
        result = build_image.check_fstab_with_generator(
            fstab_path,
            entries,
            generator_path=tmp_path / "nonexistent-generator",
            work_dir=tmp_path / "gen-missing",
            log=logs.append,
        )
        assert result.generator_available is False
        assert result.skipped_reason is not None
        assert "systemd-fstab-generator" in result.skipped_reason
        assert any("systemd-fstab-generator" in line for line in logs)

    def test_skipped_data_mount_is_logged_in_build_output(self, tmp_path: Path) -> None:
        """L5: when /sys is read-only, check_root_static prints a clear notice naming data.mount."""
        root = _make_clean_fabricated_root(tmp_path)
        logs: list[str] = []
        findings = build_image.check_root_static(
            root,
            arch="arm64",
            check_fstab_generator=True,
            work_dir=tmp_path / "gen-l5",
            log=logs.append,
        )
        assert findings == []
        # On a sandbox with read-only /sys (or missing generator), the skip MUST be named in logs.
        res = build_image.check_fstab_with_generator(
            root / "etc" / "fstab",
            build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv"),
            work_dir=tmp_path / "gen-l5-probe",
        )
        if res.data_skipped_readonly_sys:
            assert any("data.mount" in line and "/sys" in line for line in logs), logs
        elif not res.generator_available:
            assert any("systemd-fstab-generator" in line for line in logs), logs

    def test_chroot_fstab_generator_runs_inside_root_and_cleans_up_run_dir(
        self, tmp_path: Path
    ) -> None:
        """L5: inside the container, the root's own fstab generator runs via chroot <root>."""
        root = _make_clean_fabricated_root(tmp_path)
        entries = build_image.load_persistence_table(_DEPLOY_IMAGE / "persistence.tsv")
        gen_in_root = (
            root / "usr" / "lib" / "systemd" / "system-generators" / "systemd-fstab-generator"
        )
        gen_in_root.parent.mkdir(parents=True, exist_ok=True)
        gen_in_root.write_text("#!/bin/sh\n", encoding="utf-8")
        gen_in_root.chmod(0o755)

        calls: list[list[str]] = []

        def fake_runner(
            cmd: list[str], *, env: dict[str, str], **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            assert cmd[:3] == [
                "chroot",
                str(root),
                "/usr/lib/systemd/system-generators/systemd-fstab-generator",
            ]
            assert env.get("SYSTEMD_FSTAB") == "/etc/fstab"
            normal_dir = root / cmd[3].lstrip("/")
            wants = normal_dir / "local-fs.target.wants"
            wants.mkdir(parents=True, exist_ok=True)
            for entry in entries:
                if entry.kind != "bind":
                    continue
                unit = f"{build_image._systemd_escape_path(entry.target_path)}.mount"
                (normal_dir / unit).write_text(
                    "[Unit]\nBefore=local-fs.target\nRequiresMountsFor=/data\n",
                    encoding="utf-8",
                )
                (wants / unit).symlink_to(f"../{unit}")
            (normal_dir / "data.mount").write_text(
                "[Unit]\nBefore=local-fs.target\n", encoding="utf-8"
            )
            (wants / "data.mount").symlink_to("../data.mount")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res = build_image.check_fstab_with_generator(
            root / "etc" / "fstab",
            entries,
            chroot_root=root,
            runner=fake_runner,
        )
        assert len(calls) == 1
        assert res.violations == ()
        assert res.data_mount_checked is True
        assert not (root / "run" / "silvasonic-fstab-gen").exists()


# ---------------------------------------------------------------------------
# R9: justfile recipe, deploy/image/README.md, manual arm64 workflow
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR9RecipeDocsAndWorkflow:
    def test_justfile_has_vm_image_recipe(self) -> None:
        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "image-vm" in justfile
        assert "scripts/build_image.py" in justfile

    def test_deploy_image_readme_documents_build_and_vm_boot(self) -> None:
        readme = (_DEPLOY_IMAGE / "README.md").read_text(encoding="utf-8")
        for needle in (
            "AS-IS",
            "just image-vm",
            "scripts/build_image.py",
            "--update-lock",
            "--offline",
            "station-image.yml",
            "boot.img",
            "root.img",
        ):
            assert needle in readme, f"deploy/image/README.md missing {needle!r}"

    def test_manual_arm64_workflow_is_dispatch_only_least_privilege_and_sha_pinned(self) -> None:
        wf_path = _ROOT / ".github" / "workflows" / "station-image.yml"
        assert wf_path.is_file(), f"missing workflow {wf_path}"
        doc: dict[Any, Any] = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        triggers: dict[str, Any] = doc["on"] if "on" in doc else doc[True]
        assert list(triggers) == ["workflow_dispatch"]
        assert doc["permissions"] == {}

        jobs = doc["jobs"]
        assert len(jobs) == 1
        job = next(iter(jobs.values()))
        assert job["runs-on"] == "ubuntu-24.04-arm"
        assert job["permissions"].get("contents") == "read"
        for step in job["steps"]:
            if "uses" in step:
                assert _SHA_PIN_RE.match(str(step["uses"])), f"unpinned action: {step['uses']}"
        commands = "\n".join(str(step.get("run", "")) for step in job["steps"])
        assert "scripts/build_image.py" in commands
        assert "--arch arm64" in commands

        # M3: when update_lock is true, the workflow MUST upload deploy/image/packages.lock.
        upload_steps = [
            step
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        assert any(
            "deploy/image/packages.lock" in str(step.get("with", {}).get("path", ""))
            for step in upload_steps
        ), "workflow must upload updated deploy/image/packages.lock when update_lock is true"

        # L4: artifact names MUST use checked-out commit SHA (git rev-parse HEAD), not github.sha.
        assert "git rev-parse HEAD" in commands
        for step in upload_steps:
            art_name = str(step.get("with", {}).get("name", ""))
            assert "github.sha" not in art_name, (
                f"artifact {art_name!r} uses github.sha instead of checked-out commit SHA"
            )
            assert "steps." in art_name and ".outputs.sha" in art_name, art_name

    def test_r2_check_root_static_verifies_slot_switcher_program_units_and_links(
        self, tmp_path: Path
    ) -> None:
        """AB3b R2: check_root_static catches missing/non-exec slot program, units, or links."""
        clean = _make_clean_fabricated_root(tmp_path / "clean", arch="amd64")
        assert build_image.check_root_static(clean, arch="amd64", check_fstab_generator=False) == []

        # 1. Missing silvasonic-slot executable.
        no_bin = _make_clean_fabricated_root(tmp_path / "no-bin", arch="amd64")
        (no_bin / "usr" / "local" / "sbin" / "silvasonic-slot").unlink()
        findings = build_image.check_root_static(no_bin, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-slot" in f for f in findings), findings

        # 2. Non-executable silvasonic-slot binary.
        no_exec = _make_clean_fabricated_root(tmp_path / "no-exec", arch="amd64")
        (no_exec / "usr" / "local" / "sbin" / "silvasonic-slot").chmod(0o644)
        findings = build_image.check_root_static(no_exec, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-slot" in f and "executable" in f for f in findings), findings

        # 3. Missing slot switcher library module.
        no_lib = _make_clean_fabricated_root(tmp_path / "no-lib", arch="amd64")
        (no_lib / "usr" / "local" / "libexec" / "silvasonic_slot" / "cli.py").unlink()
        findings = build_image.check_root_static(no_lib, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic_slot" in f for f in findings), findings

        # 4. Missing one of the six slot units (e.g. outer-deadline.service).
        no_unit = _make_clean_fabricated_root(tmp_path / "no-unit", arch="amd64")
        (no_unit / "etc" / "systemd" / "system" / "silvasonic-slot-outer-deadline.service").unlink()
        findings = build_image.check_root_static(no_unit, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-slot-outer-deadline.service" in f for f in findings), findings

        # 5. Missing enablement symlink for silvasonic-slot-guard.service.
        no_link = _make_clean_fabricated_root(tmp_path / "no-link", arch="amd64")
        (
            no_link
            / "etc"
            / "systemd"
            / "system"
            / "multi-user.target.wants"
            / "silvasonic-slot-guard.service"
        ).unlink()
        findings = build_image.check_root_static(no_link, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-slot-guard.service" in f for f in findings), findings

    def test_hw1_r8_check_root_static_verifies_hardware_tool_unit_and_links(
        self, tmp_path: Path
    ) -> None:
        """hw1 R8: check_root_static checks silvasonic-hardware, lib, inventory unit, and link."""
        clean = _make_clean_fabricated_root(tmp_path / "hw-clean", arch="amd64")
        assert build_image.check_root_static(clean, arch="amd64", check_fstab_generator=False) == []

        # 1. Missing silvasonic-hardware entrypoint.
        no_bin = _make_clean_fabricated_root(tmp_path / "hw-no-bin", arch="amd64")
        (no_bin / "usr" / "local" / "sbin" / "silvasonic-hardware").unlink()
        f1 = build_image.check_root_static(no_bin, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-hardware" in f for f in f1), f1

        # 2. Non-executable silvasonic-hardware entrypoint.
        no_exec = _make_clean_fabricated_root(tmp_path / "hw-no-exec", arch="amd64")
        (no_exec / "usr" / "local" / "sbin" / "silvasonic-hardware").chmod(0o644)
        f2 = build_image.check_root_static(no_exec, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-hardware" in f and "executable" in f for f in f2), f2

        # 3. Missing silvasonic_hardware library module.
        no_lib = _make_clean_fabricated_root(tmp_path / "hw-no-lib", arch="amd64")
        (no_lib / "usr" / "local" / "libexec" / "silvasonic_hardware" / "bench.py").unlink()
        f3 = build_image.check_root_static(no_lib, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic_hardware" in f for f in f3), f3

        # 4. Missing silvasonic-hardware-inventory.service unit.
        no_unit = _make_clean_fabricated_root(tmp_path / "hw-no-unit", arch="amd64")
        (no_unit / "etc" / "systemd" / "system" / "silvasonic-hardware-inventory.service").unlink()
        f4 = build_image.check_root_static(no_unit, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-hardware-inventory.service" in f for f in f4), f4

        # 5. Missing enablement symlink for silvasonic-hardware-inventory.service.
        no_link = _make_clean_fabricated_root(tmp_path / "hw-no-link", arch="amd64")
        (
            no_link
            / "etc"
            / "systemd"
            / "system"
            / "multi-user.target.wants"
            / "silvasonic-hardware-inventory.service"
        ).unlink()
        f5 = build_image.check_root_static(no_link, arch="amd64", check_fstab_generator=False)
        assert any("silvasonic-hardware-inventory.service" in f for f in f5), f5

    def test_l5_static_check_knows_every_hardware_module(self) -> None:
        """L5: _REQUIRED_HARDWARE_LIB_FILES must cover every module in silvasonic_hardware."""
        hw_dir = _ROOT / "deploy" / "slot" / "usr" / "local" / "libexec" / "silvasonic_hardware"
        have = {p.name for p in hw_dir.glob("*.py")}
        known = {Path(p).name for p in build_image._REQUIRED_HARDWARE_LIB_FILES}
        assert have == known, f"missing from _REQUIRED_HARDWARE_LIB_FILES: {have - known}"
