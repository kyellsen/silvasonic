"""Memory system (/run/nextroot) builder with unit-graph + ELF closure and dead-man timer (R4)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    atomic_write_bytes,
    emit_kill_point,
    under_root,
    utc_now_iso,
)

#: Default memory system root path entered via ``systemctl soft-reboot``.
DEFAULT_NEXTROOT = Path("/run/nextroot")

#: Upper bound of the memory system's own tmpfs; it takes what is written into it (about 170 MiB).
NEXTROOT_TMPFS_SIZE = "1G"

#: How long systemd may be silent before the hardware watchdog resets the board. The dead-man
#: timer runs in the memory system: this is the net for the case in which that never starts.
MEMROOT_WATCHDOG_S = 60

#: Staged state path in memory root (under /etc so /run across soft-reboot never shadows it).
MEMROOT_STATE_DIR_REL = "etc/silvasonic-convert"

#: Unit names for the 20-minute dead-man timer (ADR-0044 §5.6, R4).
DEADMAN_TIMER_UNIT = "silvasonic-convert-deadman.timer"
DEADMAN_SERVICE_UNIT = "silvasonic-convert-deadman.service"
DEADMAN_TIMEOUT_MINUTES = 20

#: Marker file inside the memory system so steps know they run inside /run/nextroot.
MEMROOT_MARKER_REL = "etc/silvasonic-memroot"

#: ELF constants.
_ELF_MAGIC = b"\x7fELF"
_PT_LOAD = 1
_PT_DYNAMIC = 2
_PT_INTERP = 3
_DT_NULL = 0
_DT_NEEDED = 1
_DT_STRTAB = 5
_DT_STRSZ = 10
_DT_RPATH = 15
_DT_RUNPATH = 29

#: Programs required inside /run/nextroot (searched in standard bin/sbin/systemd dirs).
REQUIRED_PROGRAMS: tuple[str, ...] = (
    "systemd",
    "systemctl",
    "NetworkManager",
    "sshd",
    "e2fsck",
    "resize2fs",
    "dumpe2fs",
    "python3",
    "sh",
)

#: Optional helper programs copied when present on the host root (sshd-session, sudo, etc.).
OPTIONAL_PROGRAMS: tuple[str, ...] = (
    "systemd-journald",
    "systemd-udevd",
    "systemd-tmpfiles",
    "systemd-sysctl",
    "systemd-run",
    "nmcli",
    "wpa_supplicant",
    "dbus-daemon",
    "dbus-broker",
    "dbus-broker-launch",
    "sshd-session",
    "sftp-server",
    "sudo",
    "fsck.ext4",
    "debugfs",
    "tune2fs",
    "blkid",
    "sfdisk",
    "findmnt",
    "mount",
    "umount",
    "swapoff",
    "losetup",
    "ip",
    "iw",
    "rfkill",
    "modprobe",
    "sync",
    "kill",
    "ps",
    "sleep",
    "setsid",
)

#: Standard directories searched for programs under ``--root``.
_PROGRAM_SEARCH_DIRS: tuple[str, ...] = (
    "usr/lib/systemd",
    "lib/systemd",
    "usr/lib/openssh",
    "usr/libexec/openssh",
    "usr/sbin",
    "usr/bin",
    "sbin",
    "bin",
    "usr/libexec",
)

#: Standard directories searched for shared libraries under ``--root``.
_DEFAULT_LIB_DIRS: tuple[str, ...] = (
    "lib",
    "lib64",
    "usr/lib",
    "usr/lib64",
    "lib/aarch64-linux-gnu",
    "usr/lib/aarch64-linux-gnu",
    "lib/x86_64-linux-gnu",
    "usr/lib/x86_64-linux-gnu",
    "usr/lib/systemd",
    "lib/systemd",
    "usr/lib64/systemd",
    "usr/lib/sudo",
    "usr/libexec/sudo",
)

#: Standard directories searched for systemd unit files (in systemd precedence order).
_SYSTEMD_UNIT_SEARCH_DIRS: tuple[str, ...] = (
    "etc/systemd/system",
    "usr/lib/systemd/system",
    "lib/systemd/system",
)

#: Seed systemd units needed to boot NetworkManager, D-Bus, SSH, journald, udevd, and the timer.
_SEED_SYSTEMD_UNITS: tuple[str, ...] = (
    "default.target",
    "sysinit.target",
    "basic.target",
    "multi-user.target",
    "local-fs.target",
    "network.target",
    "network-online.target",
    "sockets.target",
    "timers.target",
    "paths.target",
    "slices.target",
    "shutdown.target",
    "reboot.target",
    "final.target",
    "NetworkManager.service",
    "NetworkManager-wait-online.service",
    "wpa_supplicant.service",
    "dbus.service",
    "dbus.socket",
    "dbus-broker.service",
    "ssh.service",
    "sshd.service",
    "systemd-journald.service",
    "systemd-journald.socket",
    "systemd-journald-dev-log.socket",
    "systemd-udevd.service",
    "systemd-udevd-control.socket",
    "systemd-udevd-kernel.socket",
    "systemd-tmpfiles-setup.service",
    "systemd-sysctl.service",
)

#: Services enabled under ``multi-user.target.wants`` when present in the memory root.
_ENABLE_IN_MULTI_USER: tuple[str, ...] = (
    "NetworkManager.service",
    "wpa_supplicant.service",
    "dbus.service",
    "dbus-broker.service",
    "ssh.service",
    "sshd.service",
)

#: Data/config directories copied from today's root into /run/nextroot.
_CONFIG_AND_DATA_DIRS: tuple[str, ...] = (
    "etc/NetworkManager",
    "etc/ssh",
    "etc/pam.d",
    "etc/security",
    "etc/sudoers.d",
    "etc/ssl/certs",
    "etc/dbus-1",
    "usr/share/dbus-1",
    "var/lib/NetworkManager",
    "var/lib/systemd/rfkill",
    "lib/firmware/brcm",
    "lib/firmware/cypress",
    "usr/lib/firmware/brcm",
    "usr/lib/firmware/cypress",
)

#: Individual config/data files copied from today's root when present.
_CONFIG_AND_DATA_FILES: tuple[str, ...] = (
    "etc/os-release",
    "etc/passwd",
    "etc/group",
    "etc/shadow",
    "etc/gshadow",
    "etc/nsswitch.conf",
    "etc/sudoers",
    "etc/hosts",
    "etc/hostname",
    "etc/machine-id",
    "etc/e2fsck.conf",
    "etc/mke2fs.conf",
    "etc/ld.so.conf",
    "lib/firmware/regulatory.db",
    "lib/firmware/regulatory.db.p7s",
    "usr/lib/firmware/regulatory.db",
    "usr/lib/firmware/regulatory.db.p7s",
)

#: Debian packages the memory system is made of. Each is taken whole, with everything it depends
#: on, from today's root: a list of single files always misses the one a program opens at run time
#: (a generator, a plugin, a helper), and which one differs between machines.
MEMROOT_PACKAGES: tuple[str, ...] = (
    "systemd",
    "systemd-sysv",
    "udev",
    "libpam-systemd",
    "dbus",
    "openssh-server",
    "network-manager",
    "wpasupplicant",
    "wireless-regdb",
    "iw",
    "rfkill",
    "iproute2",
    "e2fsprogs",
    "fdisk",
    "util-linux",
    "mount",
    "kmod",
    "procps",
    # Debian names no package as a dependency that every system has ("essential").
    "base-files",
    "base-passwd",
    "bash",
    "bsdutils",
    "coreutils",
    "dash",
    "debianutils",
    "diffutils",
    "findutils",
    "grep",
    "gzip",
    "hostname",
    "init-system-helpers",
    "libc-bin",
    "login",
    "login.defs",
    "ncurses-base",
    "ncurses-bin",
    "passwd",
    "sed",
    "sudo",
    "python3",
    "ca-certificates",
)

#: What of a package is left out: nothing of it is read by a program of the memory system.
_PACKAGE_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "boot/",
    "usr/include/",
    "usr/share/doc/",
    "usr/share/doc-base/",
    "usr/share/info/",
    "usr/share/lintian/",
    "usr/share/locale/",
    "usr/share/man/",
    "var/cache/",
    "var/lib/apt/",
)

_UNIT_DEP_KEYS: frozenset[str] = frozenset({"Requires", "Wants", "BindsTo", "Also"})
_UNIT_EXEC_KEYS: frozenset[str] = frozenset(
    {"ExecStart", "ExecStartPre", "ExecStartPost", "ExecReload", "ExecStop"}
)
_NOLOGIN_SHELLS: frozenset[str] = frozenset(
    {"/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false"}
)


@dataclass(frozen=True)
class ElfDependencies:
    """Dynamic linker and shared libraries extracted from an ELF binary or .so."""

    is_elf: bool
    interp: str | None
    needed: tuple[str, ...]
    rpaths: tuple[str, ...]


def parse_elf_dependencies(path: Path) -> ElfDependencies:
    """Parse ``PT_INTERP``, ``DT_NEEDED``, and ``DT_RPATH``/``DT_RUNPATH`` in pure Python."""
    try:
        with path.open("rb") as fh:
            ident = fh.read(16)
            if len(ident) < 16 or ident[:4] != _ELF_MAGIC:
                return ElfDependencies(False, None, (), ())

            elf_class = ident[4]  # 1 = 32-bit, 2 = 64-bit
            elf_data = ident[5]  # 1 = LE, 2 = BE
            if elf_class not in (1, 2) or elf_data not in (1, 2):
                return ElfDependencies(False, None, (), ())

            endian = "<" if elf_data == 1 else ">"
            fh.seek(0)
            if elf_class == 2:
                ehdr = fh.read(64)
                if len(ehdr) < 64:
                    return ElfDependencies(False, None, (), ())
                (
                    _e_type,
                    _e_mach,
                    _e_ver,
                    _e_entry,
                    e_phoff,
                    _e_shoff,
                    _e_flags,
                    _e_ehsize,
                    e_phentsize,
                    e_phnum,
                ) = struct.unpack_from(f"{endian}HHIQQQIHHH", ehdr, 16)
            else:
                ehdr = fh.read(52)
                if len(ehdr) < 52:
                    return ElfDependencies(False, None, (), ())
                (
                    _e_type,
                    _e_mach,
                    _e_ver,
                    _e_entry,
                    e_phoff,
                    _e_shoff,
                    _e_flags,
                    _e_ehsize,
                    e_phentsize,
                    e_phnum,
                ) = struct.unpack_from(f"{endian}HHIIIIIHHH", ehdr, 16)

            if e_phoff == 0 or e_phnum == 0 or e_phentsize == 0:
                return ElfDependencies(True, None, (), ())

            loads: list[tuple[int, int, int]] = []
            interp: str | None = None
            dyn_off: int | None = None
            dyn_sz = 0

            for idx in range(e_phnum):
                fh.seek(e_phoff + idx * e_phentsize)
                ph = fh.read(e_phentsize)
                if len(ph) < (56 if elf_class == 2 else 32):
                    continue
                if elf_class == 2:
                    (
                        p_type,
                        _p_flags,
                        p_offset,
                        p_vaddr,
                        _p_paddr,
                        p_filesz,
                        _p_memsz,
                        _p_align,
                    ) = struct.unpack_from(f"{endian}IIQQQQQQ", ph, 0)
                else:
                    (
                        p_type,
                        p_offset,
                        p_vaddr,
                        _p_paddr,
                        p_filesz,
                        _p_memsz,
                        _p_flags,
                        _p_align,
                    ) = struct.unpack_from(f"{endian}IIIIIIII", ph, 0)
                if p_type == _PT_LOAD and p_filesz > 0:
                    loads.append((p_vaddr, p_offset, p_filesz))
                elif p_type == _PT_INTERP and p_filesz > 0:
                    fh.seek(p_offset)
                    raw_interp = fh.read(p_filesz).split(b"\x00", 1)[0]
                    interp = raw_interp.decode("utf-8", errors="replace")
                elif p_type == _PT_DYNAMIC and p_filesz > 0:
                    dyn_off = p_offset
                    dyn_sz = p_filesz

            if dyn_off is None or dyn_sz == 0:
                return ElfDependencies(True, interp, (), ())

            fh.seek(dyn_off)
            dyn_raw = fh.read(dyn_sz)
            ent_fmt = f"{endian}qQ" if elf_class == 2 else f"{endian}iI"
            ent_sz = struct.calcsize(ent_fmt)

            strtab_vaddr: int | None = None
            strsz: int | None = None
            needed_offsets: list[int] = []
            rpath_offsets: list[int] = []

            for pos in range(0, len(dyn_raw) - ent_sz + 1, ent_sz):
                d_tag, d_val = struct.unpack_from(ent_fmt, dyn_raw, pos)
                if d_tag == _DT_NULL:
                    break
                if d_tag == _DT_NEEDED:
                    needed_offsets.append(d_val)
                elif d_tag == _DT_STRTAB:
                    strtab_vaddr = d_val
                elif d_tag == _DT_STRSZ:
                    strsz = d_val
                elif d_tag in (_DT_RPATH, _DT_RUNPATH):
                    rpath_offsets.append(d_val)

            if strtab_vaddr is None:
                return ElfDependencies(True, interp, (), ())

            strtab_off: int | None = None
            for vaddr, foff, fsz in loads:
                if vaddr <= strtab_vaddr < vaddr + fsz:
                    strtab_off = foff + (strtab_vaddr - vaddr)
                    break
            if strtab_off is None:
                strtab_off = strtab_vaddr

            fh.seek(strtab_off)
            read_len = strsz if (strsz is not None and strsz > 0) else 65536
            strtab = fh.read(read_len)

            def _cstr(off: int) -> str:
                if off < 0 or off >= len(strtab):
                    return ""
                end = strtab.find(b"\x00", off)
                chunk = strtab[off:] if end == -1 else strtab[off:end]
                return chunk.decode("utf-8", errors="replace")

            needed = tuple(s for s in (_cstr(o) for o in needed_offsets) if s)
            rpaths_list: list[str] = []
            for o in rpath_offsets:
                raw_rp = _cstr(o)
                for part in raw_rp.split(":"):
                    if part:
                        rpaths_list.append(part)
            return ElfDependencies(True, interp, needed, tuple(rpaths_list))
    except OSError:
        return ElfDependencies(False, None, (), ())


def _parse_ld_so_conf(root: Path) -> list[str]:
    """Read library search directories from ``/etc/ld.so.conf`` and included globs under *root*."""
    dirs: list[str] = []
    seen_files: set[Path] = set()

    def _visit(cfg_path: Path) -> None:
        if cfg_path in seen_files or not cfg_path.is_file():
            return
        seen_files.add(cfg_path)
        for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("include "):
                pattern = line[len("include ") :].strip()
                if pattern.startswith("/"):
                    base = root
                    rel_pat = pattern.lstrip("/")
                else:
                    base = cfg_path.parent
                    rel_pat = pattern
                for match in sorted(base.glob(rel_pat)):
                    _visit(match)
            else:
                dirs.append(line.lstrip("/"))

    _visit(under_root(root, "/etc/ld.so.conf"))
    return dirs


def _resolve_library_in_root(
    root: Path,
    soname: str,
    *,
    origin_rel_dir: str,
    rpaths: tuple[str, ...],
    search_dirs: tuple[str, ...],
) -> Path | None:
    """Resolve *soname* strictly inside *root* using rpaths and standard library directories."""
    if "/" in soname:
        cand = under_root(root, soname)
        return cand if (cand.exists() or cand.is_symlink()) else None

    candidate_dirs: list[str] = []
    for rp in rpaths:
        expanded = rp.replace("$ORIGIN", "/" + origin_rel_dir).replace(
            "${ORIGIN}", "/" + origin_rel_dir
        )
        candidate_dirs.append(expanded.lstrip("/"))
    candidate_dirs.extend(search_dirs)
    # A private library next to the one that needs it: the program that loads both has the path.
    candidate_dirs.append(origin_rel_dir)

    for rel_dir in candidate_dirs:
        cand = root / rel_dir / soname
        if cand.exists() or cand.is_symlink():
            return cand
    return None


def _preserve_owner_and_mode(src: Path, dst: Path) -> None:
    """Copy source UID/GID (when running as root) and permission bits onto *dst* (M2)."""
    try:
        st = src.lstat()
    except OSError:
        return
    if os.geteuid() == 0:
        with contextlib.suppress(OSError):
            os.lchown(dst, st.st_uid, st.st_gid)
    if not dst.is_symlink():
        with contextlib.suppress(OSError):
            os.chmod(dst, stat.S_IMODE(st.st_mode))


def _copy_entry_with_symlink_chain(src: Path, root: Path, nextroot: Path) -> list[Path]:
    """Copy *src* (and any symlink targets strictly inside *root*) into *nextroot*."""
    copied_real: list[Path] = []
    cur = src
    seen: set[Path] = set()
    root_resolved = root.resolve()

    while True:
        if cur in seen:
            break
        seen.add(cur)
        try:
            rel = cur.relative_to(root)
        except ValueError:
            rel = cur.resolve().relative_to(root_resolved)
        dst = nextroot / rel
        dst.parent.mkdir(parents=True, exist_ok=True)

        if cur.is_symlink():
            link_target = os.readlink(cur)
            if not dst.exists() and not dst.is_symlink():
                os.symlink(link_target, dst)
            if os.path.isabs(link_target):
                cur = root / link_target.lstrip("/")
            else:
                cur = (cur.parent / link_target).resolve()
                if not cur.is_relative_to(root_resolved):
                    break
            continue

        if cur.is_file():
            if not dst.exists():
                shutil.copy2(cur, dst)
            _preserve_owner_and_mode(cur, dst)
            copied_real.append(dst)
        break
    return copied_real


def _find_program_in_root(root: Path, name: str) -> Path | None:
    """Locate program *name* inside standard executable directories of *root*."""
    for rel_dir in _PROGRAM_SEARCH_DIRS:
        cand = root / rel_dir / name
        if cand.exists() or cand.is_symlink():
            return cand
    return None


def _find_unit_in_root(root: Path, unit_name: str) -> Path | None:
    """Locate systemd unit *unit_name* under *root* in systemd precedence order."""
    for rel_dir in _SYSTEMD_UNIT_SEARCH_DIRS:
        cand = root / rel_dir / unit_name
        if cand.exists() or cand.is_symlink():
            return cand
    return None


def _parse_unit_directives(unit_path: Path) -> tuple[list[str], list[str]]:
    """Parse referenced unit dependencies and ExecStart* executable paths from a unit file."""
    deps: list[str] = []
    execs: list[str] = []
    try:
        text = unit_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return deps, execs

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not val:
            continue
        if key in _UNIT_DEP_KEYS:
            for tok in val.split():
                if tok and not tok.startswith("%") and "@" not in tok:
                    deps.append(tok)
        elif key in _UNIT_EXEC_KEYS:
            try:
                tokens = shlex.split(val)
            except ValueError:
                tokens = val.split()
            if not tokens:
                continue
            exe = tokens[0].lstrip("-@+!:")
            if exe.startswith("/"):
                execs.append(exe)
    return deps, execs


def _resolve_usr_merged_path(root: Path, abs_path: str) -> Path | None:
    """Resolve an executable path under *root*, handling Debian usr-merge (/bin <-> /usr/bin)."""
    candidates = [abs_path]
    if abs_path.startswith(("/bin/", "/sbin/")):
        candidates.append("/usr" + abs_path)
    elif abs_path.startswith(("/usr/bin/", "/usr/sbin/")):
        candidates.append(abs_path[4:])
    for cand_str in candidates:
        cand = under_root(root, cand_str)
        if cand.exists() or cand.is_symlink():
            return cand
    return None


def _derive_login_shells_from_passwd(root: Path) -> list[str]:
    """Extract active login shell paths from ``/etc/passwd`` under *root* (H4)."""
    passwd_path = under_root(root, "/etc/passwd")
    if not passwd_path.is_file():
        return []
    shells: list[str] = []
    seen: set[str] = set()
    for line in passwd_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 7:
            continue
        shell = parts[6].strip()
        if shell.startswith("/") and shell not in _NOLOGIN_SHELLS and shell not in seen:
            seen.add(shell)
            shells.append(shell)
    return shells


def _copy_systemd_unit_graph(root: Path, nextroot: Path) -> tuple[list[Path], list[str]]:
    """Copy the systemd unit graph from *root* into *nextroot* and derive all ExecStart binaries.

    Returns ``(copied_unit_files, derived_exec_paths)``.
    """
    unit_queue: deque[str] = deque(_SEED_SYSTEMD_UNITS)
    seen_units: set[str] = set()
    copied_units: list[Path] = []
    derived_execs: list[str] = []
    seen_execs: set[str] = set()

    while unit_queue:
        unit_name = unit_queue.popleft()
        if unit_name in seen_units:
            continue
        seen_units.add(unit_name)
        src_unit = _find_unit_in_root(root, unit_name)
        if src_unit is None:
            continue
        dst_files = _copy_entry_with_symlink_chain(src_unit, root, nextroot)
        copied_units.extend(dst_files)

        # Also copy any drop-in directory ``<unit>.d/*.conf``
        for rel_dir in _SYSTEMD_UNIT_SEARCH_DIRS:
            dropin_dir = root / rel_dir / f"{unit_name}.d"
            if dropin_dir.is_dir():
                for conf in sorted(dropin_dir.glob("*.conf")):
                    if conf.is_file() or conf.is_symlink():
                        copied_units.extend(_copy_entry_with_symlink_chain(conf, root, nextroot))

        for dst_u in dst_files:
            deps, execs = _parse_unit_directives(dst_u)
            for dep in deps:
                if dep not in seen_units:
                    unit_queue.append(dep)
            for exe in execs:
                if exe not in seen_execs:
                    seen_execs.add(exe)
                    derived_execs.append(exe)

    # Synthesize minimal core targets ONLY if absent from a minimal synthetic test root
    etc_units = nextroot / "etc" / "systemd" / "system"
    etc_units.mkdir(parents=True, exist_ok=True)
    minimal_targets: tuple[tuple[str, str], ...] = (
        ("sysinit.target", "[Unit]\nDescription=System Initialization\n"),
        ("basic.target", "[Unit]\nDescription=Basic System\nRequires=sysinit.target\n"),
        ("multi-user.target", "[Unit]\nDescription=Multi-User System\nRequires=basic.target\n"),
        (
            "default.target",
            "[Unit]\nDescription=Memory System Default\nRequires=multi-user.target\n",
        ),
    )
    for target_name, fallback_text in minimal_targets:
        if _find_unit_in_root(nextroot, target_name) is None:
            (etc_units / target_name).write_text(fallback_text, encoding="utf-8")

    # Enable key network/SSH/D-Bus units in multi-user.target.wants when present in nextroot
    wants_dir = etc_units / "multi-user.target.wants"
    wants_dir.mkdir(parents=True, exist_ok=True)
    for svc_name in _ENABLE_IN_MULTI_USER:
        present = _find_unit_in_root(nextroot, svc_name)
        if present is not None:
            link_path = wants_dir / svc_name
            if not link_path.exists() and not link_path.is_symlink():
                rel_target = "/" + present.relative_to(nextroot).as_posix()
                os.symlink(rel_target, link_path)

    return copied_units, derived_execs


def _read_dpkg_status(root: Path) -> tuple[dict[str, list[list[str]]], dict[str, list[str]]]:
    """Read ``(dependencies, providers)`` of every installed package from *root*'s dpkg database.

    ``dependencies[name]`` lists the ``Depends`` and ``Pre-Depends`` of *name*, each as its
    alternatives; ``providers[virtual]`` lists the installed packages that provide *virtual*.
    """
    depends: dict[str, list[list[str]]] = {}
    providers: dict[str, list[str]] = {}
    status = under_root(root, "/var/lib/dpkg/status")
    if not status.is_file():
        return depends, providers

    def _names(value: str) -> list[list[str]]:
        groups = []
        for group in value.split(","):
            alts = [alt.split("(")[0].split(":")[0].strip() for alt in group.split("|")]
            if any(alts):
                groups.append([alt for alt in alts if alt])
        return groups

    for stanza in status.read_text(encoding="utf-8", errors="replace").split("\n\n"):
        fields: dict[str, str] = {}
        for line in stanza.splitlines():
            if line[:1].isspace() or ":" not in line:
                continue
            key, value = line.split(":", 1)
            fields[key] = value.strip()
        name = fields.get("Package")
        if name is None or not fields.get("Status", "").endswith(" installed"):
            continue
        depends.setdefault(name, []).extend(
            _names(fields.get("Pre-Depends", "")) + _names(fields.get("Depends", ""))
        )
        for group in _names(fields.get("Provides", "")):
            providers.setdefault(group[0], []).append(name)
    return depends, providers


def package_files(
    root: Path, seeds: Sequence[str] = MEMROOT_PACKAGES
) -> tuple[list[str], list[Path]]:
    """Return the installed packages *seeds* need, with themselves, and every file they own.

    A root without a dpkg database gives nothing.
    """
    depends, providers = _read_dpkg_status(root)
    wanted: set[str] = set()
    queue: deque[str] = deque(name for name in seeds if name in depends)
    while queue:
        name = queue.popleft()
        if name in wanted:
            continue
        wanted.add(name)
        for alternatives in depends[name]:
            for alt in alternatives:
                queue.extend([alt] if alt in depends else providers.get(alt, []))

    info = under_root(root, "/var/lib/dpkg/info")
    files: list[Path] = []
    for name in sorted(wanted):
        for listing in [info / f"{name}.list", *sorted(info.glob(f"{name}:*.list"))]:
            if not listing.is_file():
                continue
            for line in listing.read_text(encoding="utf-8", errors="replace").splitlines():
                rel = line.strip().lstrip("/")
                if not rel or rel == "." or rel.startswith(_PACKAGE_EXCLUDED_PREFIXES):
                    continue
                src = root / rel
                if src.is_symlink() or src.is_file():
                    files.append(src)
    return sorted(wanted), files


def _prepare_nextroot(nextroot: Path, *, own_mount: bool, mount_bin: str, umount_bin: str) -> None:
    """Give *nextroot* an empty directory, on a file system of its own where *own_mount* is set.

    Debian mounts ``/run`` with ``noexec`` and a tenth of the memory. systemd finds no usable
    init below it, and stops there for good: the dead-man timer lives in the system it did not
    start. A tmpfs of its own has neither limit.
    """
    if os.path.ismount(nextroot):
        subprocess.run([umount_bin, str(nextroot)], capture_output=True, text=True, check=False)
        if os.path.ismount(nextroot):
            raise PreconditionError(f"cannot unmount the earlier memory system at {nextroot}")
    if nextroot.exists():
        shutil.rmtree(nextroot)
    nextroot.mkdir(parents=True)
    if own_mount:
        options = f"mode=0755,size={NEXTROOT_TMPFS_SIZE}"
        proc = subprocess.run(
            [mount_bin, "-t", "tmpfs", "-o", options, "silvasonic-nextroot", str(nextroot)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise PreconditionError(f"cannot mount {nextroot}: {proc.stderr.strip()}")


def arm_runtime_watchdog(*, busctl_bin: str = "busctl") -> bool:
    """Let today's systemd feed the hardware watchdog, so that a system that stops is reset."""
    if busctl_bin == "busctl" and os.geteuid() != 0:
        return False
    proc = subprocess.run(
        [
            busctl_bin,
            "set-property",
            "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "RuntimeWatchdogUSec",
            "t",
            str(MEMROOT_WATCHDOG_S * 1_000_000),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and Path("/dev/watchdog").exists()


def assert_programs_can_run(nextroot: Path) -> None:
    """Refuse a memory system on a file system from which nothing can be started."""
    if os.statvfs(nextroot).f_flag & os.ST_NOEXEC:
        raise PreconditionError(
            f"{nextroot} is mounted noexec: systemd would find no usable init there and stop"
        )
    if not os.access(nextroot / "sbin/init", os.X_OK):
        raise PreconditionError(f"{nextroot}/sbin/init is missing or cannot be executed")


def _render_deadman_units(systemctl_rel: str) -> tuple[str, str]:
    """Render the 20-minute dead-man timer and service units (R4, ADR-0044 §5.6).

    Uses ``OnActiveSec=20min`` rather than ``OnBootSec=`` because kernel uptime
    persists across ``systemctl soft-reboot``. Both units carry
    ``DefaultDependencies=no`` so they never wait on mounts or networking.
    """
    exec_path = "/" + systemctl_rel.lstrip("/")
    timer_text = (
        "[Unit]\n"
        "Description=Silvasonic conversion dead-man reboot timer\n"
        "DefaultDependencies=no\n"
        "\n"
        "[Timer]\n"
        f"OnActiveSec={DEADMAN_TIMEOUT_MINUTES}min\n"
        "AccuracySec=1s\n"
        f"Unit={DEADMAN_SERVICE_UNIT}\n"
        "\n"
        "[Install]\n"
        "WantedBy=sysinit.target\n"
    )
    service_text = (
        "[Unit]\n"
        "Description=Silvasonic conversion dead-man forced reboot\n"
        "DefaultDependencies=no\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_path} reboot --force\n"
    )
    return timer_text, service_text


def verify_memroot_closure(nextroot: Path, *, root: Path | None = None) -> int:
    """Verify ELF closure AND systemd unit/target/ExecStart completeness inside *nextroot* (H4).

    Returns the number of verified ELF files. Raises ``PreconditionError`` if
    any ``PT_INTERP``, ``DT_NEEDED``, core target, dead-man unit, or copied
    unit's ``ExecStart=`` binary cannot be resolved inside *nextroot*. A program that
    today's *root* does not have either is no gap: its unit does not run there today.
    """
    search_dirs = tuple(dict.fromkeys([*_parse_ld_so_conf(nextroot), *_DEFAULT_LIB_DIRS]))
    missing: list[str] = []
    elf_count = 0

    for dirpath, dirnames, filenames in os.walk(nextroot):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            if p.is_symlink() or not p.is_file():
                continue
            deps = parse_elf_dependencies(p)
            if not deps.is_elf:
                continue
            elf_count += 1
            rel = p.relative_to(nextroot).as_posix()
            origin_rel_dir = p.parent.relative_to(nextroot).as_posix()
            if deps.interp is not None:
                interp_path = under_root(nextroot, deps.interp)
                if not interp_path.exists():
                    missing.append(f"{rel}: missing PT_INTERP {deps.interp}")
            for soname in deps.needed:
                resolved = _resolve_library_in_root(
                    nextroot,
                    soname,
                    origin_rel_dir=origin_rel_dir,
                    rpaths=deps.rpaths,
                    search_dirs=search_dirs,
                )
                if resolved is None or not resolved.exists():
                    missing.append(f"{rel}: missing DT_NEEDED {soname}")

    # Verify core targets & dead-man units exist inside nextroot
    for required_unit in (
        "default.target",
        "sysinit.target",
        DEADMAN_TIMER_UNIT,
        DEADMAN_SERVICE_UNIT,
    ):
        if _find_unit_in_root(nextroot, required_unit) is None:
            missing.append(f"missing systemd unit: {required_unit}")

    # Verify every ExecStart* executable referenced by any unit inside nextroot exists!
    for rel_dir in _SYSTEMD_UNIT_SEARCH_DIRS:
        udir = nextroot / rel_dir
        if not udir.is_dir():
            continue
        for ufile in sorted(udir.rglob("*")):
            if ufile.is_symlink() or not ufile.is_file():
                continue
            if ufile.suffix not in (".service", ".socket", ".timer", ".target", ".conf"):
                continue
            _deps, execs = _parse_unit_directives(ufile)
            for exe in execs:
                target = under_root(nextroot, exe)
                if not target.exists() and not target.is_symlink():
                    if root is not None and not os.path.lexists(under_root(root, exe)):
                        continue
                    rel_u = ufile.relative_to(nextroot).as_posix()
                    missing.append(f"{rel_u}: missing ExecStart binary {exe}")

    if missing:
        sample = "; ".join(missing[:10])
        raise PreconditionError(
            f"memory system closure incomplete ({len(missing)} missing items): {sample}"
        )
    return elf_count


def _dir_size_bytes(path: Path) -> int:
    """Return total byte size of all regular files below *path*."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        cur = Path(dirpath)
        for name in filenames:
            p = cur / name
            if not p.is_symlink() and p.is_file():
                total += p.lstat().st_size
    return total


def build_memroot(
    *,
    root: Path,
    nextroot: Path = DEFAULT_NEXTROOT,
    convert_src_dir: Path,
    state_dir: Path | None = None,
    mode: str = "dry_run",
    apply: bool = False,
    hook: KillHook | None = None,
    mount_bin: str = "mount",
    umount_bin: str = "umount",
) -> dict[str, Any]:
    """Assemble the memory system below *nextroot* from today's files under *root*.

    Copies the systemd unit graph (default/sysinit/multi-user/NetworkManager/
    D-Bus/SSH), derives ExecStart binaries + login shells + ELF shared-library
    closure, stages state under ``/etc/silvasonic-convert/state.json`` (never
    under ``/run``, which soft-reboot shadows), and installs/enables the
    20-minute dead-man timer with ``DefaultDependencies=no``.
    """
    found_required: dict[str, Path] = {}
    missing_programs: list[str] = []
    for prog in REQUIRED_PROGRAMS:
        located = _find_program_in_root(root, prog)
        if located is None:
            missing_programs.append(prog)
        else:
            found_required[prog] = located

    if missing_programs:
        raise PreconditionError(
            f"required program(s) missing under {root}: {', '.join(missing_programs)}"
        )

    found_optional: list[Path] = []
    for prog in OPTIONAL_PROGRAMS:
        located = _find_program_in_root(root, prog)
        if located is not None:
            found_optional.append(located)

    plan = [
        f"Memory system build plan into {nextroot} (mode={mode}):",
        f"  - Required programs: {', '.join(sorted(found_required))}",
        f"  - Optional helpers found: {len(found_optional)}",
        "  - Copy systemd unit graph and derive ExecStart binaries + login shells",
        "  - Derive and verify full ELF PT_INTERP and DT_NEEDED shared-library closure",
        "  - Copy NetworkManager profile, Wi-Fi firmware, regulatory.db, SSH host/operator keys",
        f"  - Copy conversion tool from {convert_src_dir} to /opt/silvasonic-convert",
        f"  - Install and enable {DEADMAN_TIMER_UNIT} (DefaultDependencies=no, "
        f"OnActiveSec={DEADMAN_TIMEOUT_MINUTES}min)",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    emit_kill_point(hook, "memroot.before_prepare_dirs")
    _prepare_nextroot(
        nextroot,
        own_mount=os.geteuid() == 0 and root == Path("/"),
        mount_bin=mount_bin,
        umount_bin=umount_bin,
    )
    for d in ("proc", "sys", "dev", "run", "tmp", "var/log", "etc/systemd/system"):
        (nextroot / d).mkdir(parents=True, exist_ok=True)
    os.chmod(nextroot / "tmp", 0o1777)
    # A root with a merged /usr stays one: two separate trees are what systemd no longer starts on.
    for name in ("bin", "sbin", "lib", "lib64"):
        if (root / name).is_symlink():
            link = os.readlink(root / name)
            (nextroot / name).parent.joinpath(link.lstrip("/")).mkdir(parents=True, exist_ok=True)
            os.symlink(link, nextroot / name)

    search_dirs = tuple(dict.fromkeys([*_parse_ld_so_conf(root), *_DEFAULT_LIB_DIRS]))

    queue: deque[Path] = deque()
    processed_elfs: set[Path] = set()

    def _enqueue_from_root(src_in_root: Path) -> None:
        copied = _copy_entry_with_symlink_chain(src_in_root, root, nextroot)
        for dst_file in copied:
            if dst_file not in processed_elfs:
                queue.append(dst_file)

    # 1. Copy systemd unit graph and derive all ExecStart* binaries (H4)
    emit_kill_point(hook, "memroot.before_unit_graph")
    _copied_units, unit_execs = _copy_systemd_unit_graph(root, nextroot)
    for exe in unit_execs:
        src_exe = _resolve_usr_merged_path(root, exe)
        if src_exe is not None:
            _enqueue_from_root(src_exe)
            dst_alias = under_root(nextroot, exe)
            if not dst_alias.exists() and not dst_alias.is_symlink():
                dst_alias.parent.mkdir(parents=True, exist_ok=True)
                os.symlink("/" + src_exe.relative_to(root).as_posix(), dst_alias)

    # 2. Derive operator/root login shells from /etc/passwd (H4, handling usr-merge)
    for shell_path in _derive_login_shells_from_passwd(root):
        src_shell = _resolve_usr_merged_path(root, shell_path)
        if src_shell is not None:
            _enqueue_from_root(src_shell)
            dst_alias = under_root(nextroot, shell_path)
            if not dst_alias.exists() and not dst_alias.is_symlink():
                dst_alias.parent.mkdir(parents=True, exist_ok=True)
                os.symlink("/" + src_shell.relative_to(root).as_posix(), dst_alias)

    # 3. Copy seed executables and ALL OpenSSH helper binaries (including OpenSSH 10 sshd-auth, M1)
    for p in found_required.values():
        _enqueue_from_root(p)
    for p in found_optional:
        _enqueue_from_root(p)
    for ssh_helper_dir in ("usr/lib/openssh", "usr/libexec/openssh", "lib/openssh"):
        src_ssh_dir = root / ssh_helper_dir
        if not src_ssh_dir.is_dir():
            continue
        for helper in sorted(src_ssh_dir.iterdir()):
            if helper.is_file() or helper.is_symlink():
                _enqueue_from_root(helper)

    # 4. Copy Python standard library tree when present under root
    for py_lib_parent in ("usr/lib", "usr/lib64"):
        base = root / py_lib_parent
        if base.is_dir():
            for pydir in sorted(base.glob("python3.*")):
                if pydir.is_dir() and not pydir.is_symlink():
                    for dirpath, dirnames, filenames in os.walk(pydir):
                        dirnames[:] = [
                            d for d in sorted(dirnames) if d not in ("__pycache__", "test", "tests")
                        ]
                        cur = Path(dirpath)
                        for fname in sorted(filenames):
                            src_f = cur / fname
                            if src_f.is_file() and not src_f.is_symlink():
                                _enqueue_from_root(src_f)

    # 4b. Every file of the packages the memory system is made of
    packages, owned_files = package_files(root)
    for owned in owned_files:
        _enqueue_from_root(owned)

    # 5. Copy PAM / NSS / sudo / NetworkManager plugins
    for rel_dir in _DEFAULT_LIB_DIRS:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for pat in (
            "libnss_files.so*",
            "libnss_dns.so*",
            "security/pam_*.so",
            "*.so",
            "NetworkManager/**/*.so",
        ):
            if pat == "*.so" and not rel_dir.endswith("sudo"):
                continue
            for match in sorted(base.glob(pat)):
                if match.is_file() or match.is_symlink():
                    _enqueue_from_root(match)

    emit_kill_point(hook, "memroot.before_elf_closure")
    while queue:
        dst_elf = queue.popleft()
        if dst_elf in processed_elfs:
            continue
        processed_elfs.add(dst_elf)
        deps = parse_elf_dependencies(dst_elf)
        if not deps.is_elf:
            continue
        origin_rel_dir = dst_elf.parent.relative_to(nextroot).as_posix()
        if deps.interp is not None:
            interp_src = under_root(root, deps.interp)
            if not interp_src.exists() and not interp_src.is_symlink():
                raise PreconditionError(
                    f"ELF interpreter {deps.interp} required by {dst_elf} not found under {root}"
                )
            _enqueue_from_root(interp_src)
        for soname in deps.needed:
            lib_src = _resolve_library_in_root(
                root,
                soname,
                origin_rel_dir=origin_rel_dir,
                rpaths=deps.rpaths,
                search_dirs=search_dirs,
            )
            if lib_src is None:
                raise PreconditionError(
                    f"shared library {soname} required by {dst_elf} not found under {root}"
                )
            _enqueue_from_root(lib_src)

    # 6. Copy configuration, Wi-Fi profile, firmware, regulatory db, SSH host keys & operator keys
    emit_kill_point(hook, "memroot.before_config_copy")
    for rel_dir in _CONFIG_AND_DATA_DIRS:
        src_dir = under_root(root, rel_dir)
        if not src_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(src_dir):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                src_f = cur / name
                if src_f.is_file() and not src_f.is_symlink():
                    _copy_entry_with_symlink_chain(src_f, root, nextroot)

    for rel_file in _CONFIG_AND_DATA_FILES:
        src_f = under_root(root, rel_file)
        if src_f.is_file() or src_f.is_symlink():
            _copy_entry_with_symlink_chain(src_f, root, nextroot)

    home_dir = under_root(root, "/home")
    if home_dir.is_dir():
        for auth in sorted(home_dir.glob("*/.ssh/authorized_keys")):
            if auth.is_file() and not auth.is_symlink():
                _copy_entry_with_symlink_chain(auth, root, nextroot)
                # Preserve ownership & permissions on ~/.ssh and ~/ so OpenSSH StrictModes passes
                for anc in (auth.parent.parent, auth.parent):
                    rel_anc = anc.relative_to(root)
                    dst_anc = nextroot / rel_anc
                    if dst_anc.is_dir():
                        _preserve_owner_and_mode(anc, dst_anc)
    root_auth = under_root(root, "/root/.ssh/authorized_keys")
    if root_auth.is_file() and not root_auth.is_symlink():
        _copy_entry_with_symlink_chain(root_auth, root, nextroot)
        for anc in (root_auth.parent.parent, root_auth.parent):
            rel_anc = anc.relative_to(root)
            dst_anc = nextroot / rel_anc
            if dst_anc.is_dir():
                _preserve_owner_and_mode(anc, dst_anc)

    # 7. Copy this conversion tool into /opt/silvasonic-convert
    emit_kill_point(hook, "memroot.before_tool_copy")
    tool_dst = nextroot / "opt" / "silvasonic-convert"
    shutil.copytree(
        convert_src_dir,
        tool_dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    # 8. Stage state snapshot under /etc/silvasonic-convert (NEVER under /run! H3)
    if state_dir is not None and (state_dir / "state.json").is_file():
        dst_state = nextroot / MEMROOT_STATE_DIR_REL / "state.json"
        dst_state.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(state_dir / "state.json", dst_state)

    # 9. Install and enable dead-man timer + service
    emit_kill_point(hook, "memroot.before_deadman_units")
    systemctl_rel = found_required["systemctl"].relative_to(root).as_posix()
    timer_text, svc_text = _render_deadman_units(systemctl_rel)
    unit_dir = nextroot / "etc" / "systemd" / "system"
    atomic_write_bytes(
        unit_dir / DEADMAN_TIMER_UNIT,
        timer_text.encode("utf-8"),
        mode=0o644,
        hook=hook,
        hook_prefix="memroot.deadman_timer",
    )
    atomic_write_bytes(
        unit_dir / DEADMAN_SERVICE_UNIT,
        svc_text.encode("utf-8"),
        mode=0o644,
        hook=hook,
        hook_prefix="memroot.deadman_service",
    )
    atomic_write_bytes(
        nextroot / "etc/systemd/system.conf.d/90-silvasonic-convert.conf",
        f"[Manager]\nRuntimeWatchdogSec={MEMROOT_WATCHDOG_S}s\n".encode(),
        mode=0o644,
        hook=hook,
        hook_prefix="memroot.watchdog",
    )
    wants_dir = unit_dir / "sysinit.target.wants"
    wants_dir.mkdir(parents=True, exist_ok=True)
    wants_link = wants_dir / DEADMAN_TIMER_UNIT
    if wants_link.is_symlink() or wants_link.exists():
        wants_link.unlink()
    os.symlink(f"../{DEADMAN_TIMER_UNIT}", wants_link)

    # 10. Verify ELF dependency closure AND systemd unit/ExecStart completeness
    verified_elfs = verify_memroot_closure(nextroot, root=root)
    total_bytes = _dir_size_bytes(nextroot)

    marker = {
        "schema_version": 1,
        "built_at": utc_now_iso(),
        "mode": mode,
        "total_bytes": total_bytes,
        "verified_elf_count": verified_elfs,
        "packages": packages,
        "deadman_timeout_minutes": DEADMAN_TIMEOUT_MINUTES,
    }
    atomic_write_bytes(
        nextroot / MEMROOT_MARKER_REL,
        (json.dumps(marker, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode=0o644,
        hook=hook,
        hook_prefix="memroot.marker",
    )

    print(
        f"Built memory system at {nextroot}: {total_bytes / (1024 * 1024):.1f} MiB, "
        f"{len(packages)} packages, {verified_elfs} ELF binaries/libraries verified, "
        f"dead-man timer enabled ({DEADMAN_TIMEOUT_MINUTES} min)."
    )
    return {
        "status": "built",
        "nextroot": str(nextroot),
        "total_bytes": total_bytes,
        "verified_elf_count": verified_elfs,
    }


def enter_soft_reboot(
    *,
    nextroot: Path = DEFAULT_NEXTROOT,
    systemctl_bin: str = "systemctl",
    swapoff_bin: str = "swapoff",
    busctl_bin: str = "busctl",
    apply: bool = False,
) -> dict[str, Any]:
    """Disable swap (releasing loop-mounted swap files, A-25) and run ``systemctl soft-reboot``."""
    print("Will disable swap (swapoff -a) and enter memory system via `systemctl soft-reboot`.")
    if not apply:
        return {"status": "dry_run"}
    assert_programs_can_run(nextroot)
    if not arm_runtime_watchdog(busctl_bin=busctl_bin):
        print(
            "WARNING: no hardware watchdog: if the memory system does not start, "
            "only cycling the power brings the station back.",
            file=sys.stderr,
        )
    with contextlib.suppress(OSError):
        subprocess.run([swapoff_bin, "-a"], capture_output=True, text=True, check=False)
    proc = subprocess.run(
        [systemctl_bin, "soft-reboot"], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise ConvertError(
            f"systemctl soft-reboot failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    return {"status": "soft_reboot_triggered"}


def is_deadman_timer_active(*, systemctl_bin: str = "systemctl") -> bool:
    """Return True iff the dead-man timer is currently active."""
    proc = subprocess.run(
        [systemctl_bin, "is-active", DEADMAN_TIMER_UNIT],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def stop_deadman_timer(*, systemctl_bin: str = "systemctl") -> None:
    """Stop the dead-man timer and verify it is no longer active before any disk write (R4)."""
    proc = subprocess.run(
        [systemctl_bin, "stop", DEADMAN_TIMER_UNIT],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PreconditionError(
            f"failed to stop {DEADMAN_TIMER_UNIT} (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    if is_deadman_timer_active(systemctl_bin=systemctl_bin):
        raise PreconditionError(
            f"refusing to write: {DEADMAN_TIMER_UNIT} is still active after stop"
        )


def is_device_mounted(device_path: Path, *, proc_mounts: Path = Path("/proc/mounts")) -> bool:
    """Return True if *device_path* (or its resolved target) appears in ``/proc/mounts``."""
    if not proc_mounts.is_file():
        return False
    targets = {str(device_path)}
    with contextlib.suppress(OSError):
        targets.add(str(device_path.resolve()))
    for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if parts and parts[0] in targets:
            return True
    return False


#: ``ioctl`` that takes the backing file from a loop device (``linux/loop.h``).
LOOP_CLR_FD = 0x4C01


def _detach_loop_device(device: Path) -> None:
    fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC)
    try:
        fcntl.ioctl(fd, LOOP_CLR_FD, 0)
    finally:
        os.close(fd)


def _sysfs_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def release_root_partition(
    root_part_path: Path,
    *,
    memroot_root: Path = Path("/"),
    wait_s: float = 10.0,
    detach_loop: Callable[[Path], None] = _detach_loop_device,
) -> list[str]:
    """Free the station's root partition for this program alone, or refuse.

    ``/proc/mounts`` names the mounts of this system only. The file system of the system that
    was left stays in use while a swap file on it backs a loop device, and that one a zram
    device: ``swapoff`` ends neither. e2fsck then refuses the partition. Every loop device in
    the memory system comes from the system that was left, since it makes none itself.
    """
    blocks = memroot_root / "sys" / "block"
    released: list[str] = []
    in_use = _sysfs_text(memroot_root / "proc" / "swaps")
    for zram in sorted(blocks.glob("zram*")):
        backing = _sysfs_text(zram / "backing_dev")
        if backing in ("", "none") or f"/dev/{zram.name} " in in_use:
            continue
        with contextlib.suppress(OSError):
            (zram / "reset").write_text("1", encoding="utf-8")
            released.append(f"{zram.name} (backed by {backing})")
    for loop in sorted(blocks.glob("loop*")):
        backing = _sysfs_text(loop / "loop" / "backing_file")
        if not backing:
            continue
        with contextlib.suppress(OSError):
            detach_loop(memroot_root / "dev" / loop.name)
            released.append(f"{loop.name} (backed by {backing})")

    deadline = time.monotonic() + wait_s
    while True:
        try:
            # On a block device O_EXCL fails while the kernel or a program has claimed it.
            os.close(os.open(root_part_path, os.O_RDONLY | os.O_EXCL | os.O_CLOEXEC))
            break
        except OSError as exc:
            if exc.errno != errno.EBUSY:
                raise PreconditionError(f"cannot open {root_part_path}: {exc}") from exc
            if time.monotonic() >= deadline:
                raise PreconditionError(
                    f"{root_part_path} is still in use by the system that was left "
                    f"(released: {', '.join(released) or 'nothing'}); nothing was written"
                ) from exc
            time.sleep(0.5)
    for item in released:
        print(f"Released {item}")
    return released
