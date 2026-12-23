"""Unit tests for Step 2 UID/GID 450 migration and rollback (R6, R11)."""

from __future__ import annotations

import importlib
import os
import stat
import struct
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"


def _import_modules() -> tuple[Any, Any]:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    common = importlib.import_module("_convert.common")
    step2 = importlib.import_module("_convert.step2")
    return common, step2


def _encode_posix_acl(entries: list[tuple[int, int, int]]) -> bytes:
    """Encode Linux ``system.posix_acl_access`` binary xattr payload."""
    buf = bytearray(struct.pack("<I", 0x0002))
    for tag, perm, ident in entries:
        buf.extend(struct.pack("<HHI", tag, perm, ident))
    return bytes(buf)


class _SimulatedFsOps:
    """In-memory UID/GID, mode, xattr, and time tracker mimicking Linux kernel chown semantics.

    Crucially mirrors two real Linux kernel behaviors so unit tests prove our
    preservation logic without root:
    1. ``lchown`` clears ``S_ISUID`` and ``S_ISGID`` on non-symlinks.
    2. ``chmod`` overwrites ``ACL_MASK`` in ``system.posix_acl_access`` if an ACL exists.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.owners: dict[str, tuple[int, int]] = {}
        self.modes: dict[str, int] = {}
        self.xattrs: dict[tuple[str, str], bytes] = {}
        self.times: dict[str, tuple[int, int]] = {}

    def _key(self, path: Path) -> str:
        # Never resolve the final symlink component: lstat/lchown operate on the link itself!
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    def seed(
        self,
        path: Path,
        uid: int,
        gid: int,
        mode: int,
        *,
        acl_access: bytes | None = None,
        acl_default: bytes | None = None,
        times_ns: tuple[int, int] = (1_700_000_000_000_000_000, 1_700_000_123_456_789_000),
    ) -> None:
        k = self._key(path)
        self.owners[k] = (uid, gid)
        self.modes[k] = mode
        self.times[k] = times_ns
        if acl_access is not None:
            self.xattrs[(k, "system.posix_acl_access")] = acl_access
        if acl_default is not None:
            self.xattrs[(k, "system.posix_acl_default")] = acl_default

    def lstat(self, path: Path) -> Any:
        real = os.lstat(path)
        k = self._key(path)
        uid, gid = self.owners.get(k, (0, 0))
        file_type = stat.S_IFMT(real.st_mode)
        perm = self.modes.get(k, stat.S_IMODE(real.st_mode))
        atime_ns, mtime_ns = self.times.get(k, (real.st_atime_ns, real.st_mtime_ns))

        class _St:
            st_mode = file_type | perm
            st_uid = uid
            st_gid = gid
            st_atime_ns = atime_ns
            st_mtime_ns = mtime_ns
            st_dev = real.st_dev

        return _St()

    def lchown(self, path: Path, uid: int, gid: int) -> None:
        k = self._key(path)
        cur_uid, cur_gid = self.owners.get(k, (0, 0))
        new_uid = cur_uid if uid == -1 else uid
        new_gid = cur_gid if gid == -1 else gid
        self.owners[k] = (new_uid, new_gid)
        # Linux kernel clears setuid/setgid bits on chown of non-symlinks!
        if not path.is_symlink() and k in self.modes:
            self.modes[k] &= ~(stat.S_ISUID | stat.S_ISGID)

    def chmod(self, path: Path, mode: int) -> None:
        k = self._key(path)
        self.modes[k] = mode
        # Linux kernel overwrites ACL_MASK perm bits on chmod when an access ACL exists!
        if (k, "system.posix_acl_access") in self.xattrs:
            raw = bytearray(self.xattrs[(k, "system.posix_acl_access")])
            for off in range(4, len(raw), 8):
                tag, _perm, ident = struct.unpack_from("<HHI", raw, off)
                if tag == 0x0010:  # ACL_MASK
                    struct.pack_into("<HHI", raw, off, tag, (mode >> 3) & 0o7, ident)
            self.xattrs[(k, "system.posix_acl_access")] = bytes(raw)

    def utime(self, path: Path, ns: tuple[int, int]) -> None:
        self.times[self._key(path)] = ns

    def getxattr(self, path: Path, name: str) -> bytes | None:
        return self.xattrs.get((self._key(path), name))

    def setxattr(self, path: Path, name: str, value: bytes) -> None:
        self.xattrs[(self._key(path), name)] = value

    def snapshot(self) -> dict[str, Any]:
        return {
            "owners": dict(self.owners),
            "modes": dict(self.modes),
            "xattrs": {f"{k}:{n}": v.hex() for (k, n), v in sorted(self.xattrs.items())},
            "times": dict(self.times),
        }


def _setup_step2_fixture(
    base: Path, common: Any, *, old_uid: int = 996, old_gid: int = 995
) -> tuple[Path, Path, _SimulatedFsOps, Path]:
    """Create fabricated root, state_dir, and simulated FS metadata for Step 2 tests."""
    root = base / "root"
    (root / "etc").mkdir(parents=True)
    (root / "var/lib/silvasonic/database").mkdir(parents=True)
    (root / "var/lib/silvasonic/recorder").mkdir(parents=True)
    (root / "var/lib/silvasonic/network-helper").mkdir(parents=True)
    (root / "var/cache/outside-silvasonic").mkdir(parents=True)
    (root / "opt/silvasonic").mkdir(parents=True)

    (root / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/bash\n"
        f"silvasonic:x:{old_uid}:{old_gid}:Silvasonic:/var/lib/silvasonic:/usr/sbin/nologin\n",
        encoding="utf-8",
    )
    (root / "etc/group").write_text(
        f"root:x:0:\nsilvasonic:x:{old_gid}:\n",
        encoding="utf-8",
    )

    f_both = root / "var/lib/silvasonic/database/silvasonic.db"
    f_both.write_bytes(b"SQLITE")
    f_uid_only = root / "var/lib/silvasonic/recorder/uid_only.flac"
    f_uid_only.write_bytes(b"UIDONLY")
    f_gid_only = root / "var/lib/silvasonic/recorder/gid_only.flac"
    f_gid_only.write_bytes(b"GIDONLY")
    f_setid_acl = root / "var/lib/silvasonic/recorder/special_acl.bin"
    f_setid_acl.write_bytes(b"SETIDACL")
    f_nh = root / "var/lib/silvasonic/network-helper/state.json"
    f_nh.write_text("{}\n", encoding="utf-8")
    f_outside = root / "var/cache/outside-silvasonic/stray.dat"
    f_outside.write_bytes(b"OUTSIDE")
    f_symlink = root / "var/lib/silvasonic/recorder/link.flac"
    os.symlink("uid_only.flac", f_symlink)

    ops = _SimulatedFsOps(root)
    ops.seed(root / "var/lib/silvasonic", old_uid, old_gid, 0o755)
    ops.seed(root / "var/lib/silvasonic/database", old_uid, old_gid, 0o750)
    ops.seed(root / "var/lib/silvasonic/recorder", old_uid, old_gid, 0o2750)
    ops.seed(root / "var/lib/silvasonic/network-helper", 0, 0, 0o700)
    ops.seed(f_nh, 0, 0, 0o600)
    ops.seed(f_both, old_uid, old_gid, 0o640)
    ops.seed(f_uid_only, old_uid, 0, 0o644)
    ops.seed(f_gid_only, 0, old_gid, 0o640)

    # Set-UID + Set-GID + POSIX ACL with explicit ACL_USER(old_uid), ACL_GROUP(old_gid), ACL_MASK=7
    orig_acl = _encode_posix_acl(
        [
            (0x0001, 7, 0xFFFFFFFF),  # ACL_USER_OBJ
            (0x0002, 5, old_uid),  # ACL_USER(old_uid)
            (0x0004, 5, 0xFFFFFFFF),  # ACL_GROUP_OBJ
            (0x0008, 4, old_gid),  # ACL_GROUP(old_gid)
            (0x0010, 7, 0xFFFFFFFF),  # ACL_MASK (rwx = 7, differs from group mode bits 0o5!)
            (0x0020, 0, 0xFFFFFFFF),  # ACL_OTHER
        ]
    )
    ops.seed(
        f_setid_acl,
        old_uid,
        old_gid,
        0o6750,  # S_ISUID | S_ISGID | 0750
        acl_access=orig_acl,
        times_ns=(1_701_000_000_111_222_333, 1_702_000_000_444_555_666),
    )
    ops.seed(f_outside, old_uid, 0, 0o600)
    ops.seed(f_symlink, old_uid, old_gid, 0o777)

    # State dir seeded with step 0 & step 1 proven, copies verified
    state_dir = base / "state"
    state = common.new_initial_state(
        disk_fingerprint={"disk_size_bytes": 1000, "sector_size": 512, "table_type": "mbr"},
        target_layout={},
        station_user={"name": "silvasonic", "uid": old_uid, "gid": old_gid},
    )
    state["copies"]["verified"] = True
    state["steps"]["0"] = {"status": "proven"}
    state["steps"]["1"] = {"status": "proven"}
    common.StateStore(state_dir).save(state)

    fake_systemctl = base / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)

    return root, state_dir, ops, fake_systemctl


class TestStep2UidMigrationAndRollback:
    """R6 & R11: Idempotent UID/GID 450 migration, preservation, every kill point, and rollback."""

    def test_step2_migrates_owner_group_acls_setid_times_outside_and_preserves_network_helper(
        self, tmp_path: Path
    ) -> None:
        common, step2 = _import_modules()
        root, state_dir, ops, fake_sc = _setup_step2_fixture(tmp_path, common)
        initial_snap = ops.snapshot()
        initial_passwd = (root / "etc/passwd").read_text(encoding="utf-8")
        initial_group = (root / "etc/group").read_text(encoding="utf-8")

        res = step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(fake_sc),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )
        assert res["status"] == "proven"

        # /etc/passwd and /etc/group updated to 450:450
        assert "silvasonic:x:450:450:" in (root / "etc/passwd").read_text(encoding="utf-8")
        assert "silvasonic:x:450:" in (root / "etc/group").read_text(encoding="utf-8")

        # Owner and group migrated SEPARATELY!
        assert ops.owners["var/lib/silvasonic/database/silvasonic.db"] == (450, 450)
        assert ops.owners["var/lib/silvasonic/recorder/uid_only.flac"] == (450, 0)
        assert ops.owners["var/lib/silvasonic/recorder/gid_only.flac"] == (0, 450)
        assert ops.owners["var/lib/silvasonic/recorder/link.flac"] == (450, 450)

        # Outside data root discovered by walking, not assumed!
        assert ops.owners["var/cache/outside-silvasonic/stray.dat"] == (450, 0)

        # network-helper/ stays root:root (0:0) with mode 0700!
        assert ops.owners["var/lib/silvasonic/network-helper"] == (0, 0)
        assert ops.modes["var/lib/silvasonic/network-helper"] == 0o700
        assert ops.owners["var/lib/silvasonic/network-helper/state.json"] == (0, 0)

        # Set-UID, Set-GID, times, AND POSIX ACL (including ACL_MASK=7 & rewritten IDs) survived!
        k_acl = "var/lib/silvasonic/recorder/special_acl.bin"
        assert ops.owners[k_acl] == (450, 450)
        assert ops.modes[k_acl] == 0o6750
        assert ops.times[k_acl] == (1_701_000_000_111_222_333, 1_702_000_000_444_555_666)
        expected_acl_after = _encode_posix_acl(
            [
                (0x0001, 7, 0xFFFFFFFF),
                (0x0002, 5, 450),
                (0x0004, 5, 0xFFFFFFFF),
                (0x0008, 4, 450),
                (0x0010, 7, 0xFFFFFFFF),  # ACL_MASK preserved at 7!
                (0x0020, 0, 0xFFFFFFFF),
            ]
        )
        assert ops.xattrs[(k_acl, "system.posix_acl_access")] == expected_acl_after

        # Way back is the exact same code with numbers exchanged -> restores initial state!
        rb = step2.run_step2_rollback(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(fake_sc),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )
        assert rb["status"] == "rolled_back"
        assert ops.snapshot() == initial_snap
        assert (root / "etc/passwd").read_text(encoding="utf-8") == initial_passwd
        assert (root / "etc/group").read_text(encoding="utf-8") == initial_group

    def test_step2_interruptible_at_every_kill_point_and_resumable(self, tmp_path: Path) -> None:
        common, step2 = _import_modules()

        # First collect EVERY kill point visited in a clean run
        root_all, state_all, ops_all, fake_sc = _setup_step2_fixture(tmp_path / "all", common)
        visited: list[str] = []
        step2.run_step2(
            root=root_all,
            state_dir=state_all,
            systemctl_bin=str(fake_sc),
            fs_ops=ops_all,
            check_processes=False,
            apply=True,
            hook=visited.append,
        )
        expected_final_snap = ops_all.snapshot()
        assert len(visited) >= 10

        # Kill at EVERY single visited point, then resume by running step2 --apply again!
        for idx, kill_point in enumerate(visited):
            r_dir, s_dir, ops_k, sc_k = _setup_step2_fixture(tmp_path / f"k_{idx}", common)

            def _make_hook(target: str) -> Any:
                def _hook(pt: str) -> None:
                    if pt == target:
                        raise common.SimulatedKillError(pt)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step2.run_step2(
                    root=r_dir,
                    state_dir=s_dir,
                    systemctl_bin=str(sc_k),
                    fs_ops=ops_k,
                    check_processes=False,
                    apply=True,
                    hook=_make_hook(kill_point),
                )

            # Running step2 --apply again MUST complete cleanly to the exact final state!
            resumed = step2.run_step2(
                root=r_dir,
                state_dir=s_dir,
                systemctl_bin=str(sc_k),
                fs_ops=ops_k,
                check_processes=False,
                apply=True,
            )
            assert resumed["status"] == "proven"
            assert ops_k.snapshot() == expected_final_snap
            assert "silvasonic:x:450:450:" in (r_dir / "etc/passwd").read_text(encoding="utf-8")
            assert "silvasonic:x:450:" in (r_dir / "etc/group").read_text(encoding="utf-8")

    def test_h5_walks_after_stopping_units_and_restarts_units_on_failure(
        self, tmp_path: Path
    ) -> None:
        """H5: Files promoted while stopping are migrated, and any failure restarts units."""
        common, step2 = _import_modules()

        # Scenario A: Recorder promotes .buffer/in_flight.flac -> data/raw/promoted.flac
        # during `systemctl stop`!
        root_a, state_a, ops_a, _ = _setup_step2_fixture(tmp_path / "scen_a", common)
        buf_file = root_a / "var/lib/silvasonic/recorder/.buffer/in_flight.flac"
        buf_file.parent.mkdir(parents=True, exist_ok=True)
        buf_file.write_bytes(b"INFLIGHT")
        promoted_file = root_a / "var/lib/silvasonic/recorder/promoted.flac"
        ops_a.seed(buf_file, 996, 995, 0o644)
        ops_a.seed(promoted_file, 996, 995, 0o644)

        sc_a = tmp_path / "scen_a/systemctl"
        sc_a.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = "stop" ] && [ -f {str(buf_file)!r} ]; then '
            f"mv {str(buf_file)!r} {str(promoted_file)!r}; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        sc_a.chmod(0o755)

        res_a = step2.run_step2(
            root=root_a,
            state_dir=state_a,
            systemctl_bin=str(sc_a),
            fs_ops=ops_a,
            check_processes=False,
            apply=True,
        )
        assert res_a["status"] == "proven"
        # Promoted file MUST have been discovered (walk ran after stop) and chowned to 450:450!
        assert ops_a.owners["var/lib/silvasonic/recorder/promoted.flac"] == (450, 450)

        # Scenario B: Failure after stopping units (e.g. UID 450 conflict in /etc/passwd)
        # MUST restart station units so recording is not left down!
        root_b, state_b, ops_b, _ = _setup_step2_fixture(tmp_path / "scen_b", common)
        (root_b / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "silvasonic:x:996:995:Silvasonic:/var/lib/silvasonic:/usr/sbin/nologin\n"
            "conflict:x:450:450:Conflict:/nonexistent:/usr/sbin/nologin\n",
            encoding="utf-8",
        )
        sc_log = tmp_path / "scen_b/sc_log.txt"
        sc_b = tmp_path / "scen_b/systemctl"
        sc_b.write_text(
            f'#!/bin/sh\necho "$1 $2" >> {str(sc_log)!r}\nexit 0\n',
            encoding="utf-8",
        )
        sc_b.chmod(0o755)

        with pytest.raises(common.PreconditionError, match="450"):
            step2.run_step2(
                root=root_b,
                state_dir=state_b,
                systemctl_bin=str(sc_b),
                fs_ops=ops_b,
                check_processes=False,
                apply=True,
            )

        logged = sc_log.read_text(encoding="utf-8").splitlines()
        assert any(line.startswith("stop ") for line in logged)
        assert any(line.startswith("start silvasonic.target") for line in logged), (
            f"units were left stopped after failure: {logged}"
        )

    def test_r2_l1_step2_kill_between_lchown_and_chmod_preserves_setid_and_acls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 L1: Kill between lchown and chmod must still restore set-id bits on rerun."""
        common, step2 = _import_modules()
        root, state_dir, ops, fake_systemctl = _setup_step2_fixture(tmp_path, common)
        target = root / "var/lib/silvasonic/recorder/special_acl.bin"
        real_chmod = ops.chmod

        def _chmod_killing(path: Path, mode: int) -> None:
            if path == target:
                raise common.SimulatedKillError("power cut after lchown, before chmod")
            real_chmod(path, mode)

        monkeypatch.setattr(ops, "chmod", _chmod_killing)
        with pytest.raises(common.SimulatedKillError):
            step2.run_step2(
                root=root,
                state_dir=state_dir,
                systemctl_bin=str(fake_systemctl),
                fs_ops=ops,
                check_processes=False,
                apply=True,
            )

        monkeypatch.setattr(ops, "chmod", real_chmod)
        res = step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(fake_systemctl),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )
        assert res["status"] == "proven"
        key = "var/lib/silvasonic/recorder/special_acl.bin"
        assert ops.owners[key] == (450, 450)
        assert ops.modes[key] & (stat.S_ISUID | stat.S_ISGID) == (stat.S_ISUID | stat.S_ISGID)

    def test_r3_l4_step2_arms_pid1_restart_guard_before_stopping_units(
        self, tmp_path: Path
    ) -> None:
        """Review 3 L4: arm a PID 1 restart guard via systemd-run before stopping units."""
        import json

        common, step2 = _import_modules()
        root, state_dir, ops, _ = _setup_step2_fixture(tmp_path, common)

        order_log = tmp_path / "step2_guard.jsonl"
        log_py = tmp_path / "log.py"
        log_py.write_text(
            "import json, sys\n"
            f"with open({str(order_log)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        sc = fake_bin / "systemctl"
        sc.write_text(
            f'#!/bin/sh\n{sys.executable} {log_py} systemctl "$@"\nexit 0\n',
            encoding="utf-8",
        )
        sc.chmod(0o755)
        sr = fake_bin / "systemd-run"
        sr.write_text(
            f'#!/bin/sh\n{sys.executable} {log_py} systemd-run "$@"\nexit 0\n',
            encoding="utf-8",
        )
        sr.chmod(0o755)

        res = step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(sc),
            systemd_run_bin=str(sr),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )
        assert res["status"] == "proven"

        calls = [json.loads(ln) for ln in order_log.read_text(encoding="utf-8").splitlines()]
        arm_idx = next(
            (
                i
                for i, c in enumerate(calls)
                if c[0] == "systemd-run" and "silvasonic.target" in " ".join(c)
            ),
            None,
        )
        stop_idx = next(i for i, c in enumerate(calls) if c[:2] == ["systemctl", "stop"])
        start_idx = next(
            i for i, c in enumerate(calls) if c[:3] == ["systemctl", "start", "silvasonic.target"]
        )
        cancel_idx = next(
            (
                i
                for i, c in enumerate(calls)
                if c[:2] == ["systemctl", "stop"] and "step2-guard" in " ".join(c)
            ),
            None,
        )
        assert arm_idx is not None and arm_idx < stop_idx < start_idx
        assert cancel_idx is not None and start_idx < cancel_idx

    def test_a_late_sign_in_ends_before_the_walk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What its shell writes last has the old number and has to be walked too."""
        common, step2 = _import_modules()
        root, state_dir, ops, systemctl = _setup_step2_fixture(tmp_path, common)
        order: list[str] = []
        walk = step2._walk_candidates

        def note_walk(*args: Any, **kwargs: Any) -> Any:
            order.append("walk")
            return walk(*args, **kwargs)

        monkeypatch.setattr(step2, "_walk_candidates", note_walk)
        monkeypatch.setattr(step2, "_end_processes", lambda *_a, **_k: order.append("ended"))
        monkeypatch.setattr(step2.login, "keep_open", lambda **_k: True)
        monkeypatch.setattr(step2.login, "close", lambda **_k: None)
        monkeypatch.setattr(step2.login, "announce_end", lambda _uid: None)
        monkeypatch.setattr(step2.login, "has_session", lambda _uid: True)
        monkeypatch.setattr(step2.login, "end_sessions", lambda *_a, **_k: order.append("late"))
        step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(systemctl),
            fs_ops=ops,
            check_processes=True,
            apply=True,
        )
        assert order[:3] == ["ended", "late", "walk"]

    def test_step2_brings_the_runtime_directory_along(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``/run`` is a file system of its own; its lock files kept the Recorder from starting."""
        common, step2 = _import_modules()
        root, state_dir, ops, systemctl = _setup_step2_fixture(tmp_path, common)
        monkeypatch.setattr(step2, "_SKIP_TOP_DIRS", step2._SKIP_TOP_DIRS | {"run"})
        lock = root / "run/silvasonic/mic-1/.instance.lock"
        socket_dir = root / "run/silvasonic-network-helper"
        lock.parent.mkdir(parents=True)
        lock.touch()
        socket_dir.mkdir()
        station = [lock.parent.parent, lock.parent, lock]
        for path in station:
            ops.seed(path, 996, 995, 0o755)
        ops.seed(socket_dir, 0, 995, 0o750)

        def run(function: Any) -> None:
            function(
                root=root,
                state_dir=state_dir,
                systemctl_bin=str(systemctl),
                fs_ops=ops,
                check_processes=False,
                apply=True,
            )

        def owners(path: Path) -> tuple[int, int]:
            st = ops.lstat(path)
            return (st.st_uid, st.st_gid)

        run(step2.run_step2)
        assert {owners(path) for path in station} == {(450, 450)}
        assert owners(socket_dir) == (0, 450)
        run(step2.run_step2_rollback)
        assert {owners(path) for path in station} == {(996, 995)}
        assert owners(socket_dir) == (0, 995)

    def test_step2_waits_for_every_service_and_starts_the_recorders_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The target pulls its services down, but ``systemctl stop`` does not wait for them.

        And it does not know the Recorders: without their names recording rests until a reboot.
        """
        common, step2 = _import_modules()
        monkeypatch.setattr(step2, "_RECORDER_SETTLE_S", 0)
        root, state_dir, ops, _ = _setup_step2_fixture(tmp_path, common)
        recorder = "silvasonic-recorder@mic-1.service"
        log = tmp_path / "calls"
        sc = tmp_path / "fake-systemctl"
        sc.write_text(
            f'#!/bin/sh\necho "$*" >> {log}\n'
            'if [ "$1" = list-units ]; then\n'
            f'  echo "{recorder} loaded active running Recorder"\n'
            '  echo "silvasonic-api.service loaded active running API"\n'
            '  echo "silvasonic-convert-step2-guard.service loaded active running Guard"\n'
            "fi\n",
            encoding="utf-8",
        )
        sc.chmod(0o755)

        step2.run_step2(
            root=root,
            state_dir=state_dir,
            systemctl_bin=str(sc),
            fs_ops=ops,
            check_processes=False,
            apply=True,
        )

        calls = [line.split() for line in log.read_text(encoding="utf-8").splitlines()]
        stop = next(c for c in calls if c[0] == "stop")
        assert {"silvasonic.target", "silvasonic-api.service", recorder} <= set(stop)
        assert not any("convert" in name for name in stop)
        assert ["start", recorder] in calls
        assert calls.index(stop) < calls.index(["start", recorder])
