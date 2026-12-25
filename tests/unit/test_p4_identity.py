"""Unit tests for ADR-0056 P4: identity commands, offline mounted trees, and helper move.

Covers brief requirements:
- R1: ``init-identity``, ``set-gateway-login``, ``set-fleet``, ``set-network-helper``;
  secrets from stdin/prompt only (never CLI arguments), never leaked to output/logs.
- R2: Fresh station identity + persisted ``station-id`` adopted from existing DB.
- R3: ``/etc/silvasonic`` holds identity and operator settings only; every write is
  atomic with owner and mode set on the file descriptor before rename.
- R4: One-time move of ``silvasonic-network-helper.service`` enablement link to the
  marker only after post-switch verification passes, and rollback putting the link back.
- R8: Every R1 command works on an offline mounted tree (``--root`` or
  ``--identity-dir <data>/identity``) with no ``systemctl`` and no workstation account
  lookup (fixed numeric UID/GID from ``deploy/native/sysusers/silvasonic.conf``),
  and the writing functions are importable without the CLI.
"""

from __future__ import annotations

import contextlib
import ctypes
import grp
import importlib.util
import json
import os
import pwd
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_NATIVE_DIR = _ROOT / "deploy" / "native"
_INSTALL_SCRIPT = _NATIVE_DIR / "install.py"
_SYSUSERS_CONF = _NATIVE_DIR / "sysusers" / "silvasonic.conf"


def _load_install() -> Any:
    spec = importlib.util.spec_from_file_location("silvasonic_install_p4_test", _INSTALL_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_stage2_helpers() -> Any:
    path = _ROOT / "tests" / "unit" / "test_stage2_installer.py"
    spec = importlib.util.spec_from_file_location("silvasonic_stage2_helpers_p4", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _verify_bcrypt_with_libcrypt(password: str, bcrypt_hash: str) -> bool:
    for libname in ("libcrypt.so.2", "libcrypt.so.1"):
        try:
            lib = ctypes.CDLL(libname)
        except OSError:
            continue
        lib.crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        lib.crypt.restype = ctypes.c_char_p
        out = lib.crypt(password.encode("utf-8"), bcrypt_hash.encode("ascii"))
        return bool(out and out.decode("ascii") == bcrypt_hash)
    raise AssertionError("libcrypt not available for bcrypt verification")


_REAL_GETEUID = os.geteuid
_IDENTITY_SUBCOMMANDS = frozenset(
    {"init-identity", "set-gateway-login", "set-fleet", "set-network-helper"}
)


def _run_cli(
    argv: list[str],
    *,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    allow_unprivileged: bool = True,
) -> tuple[int, dict[str, Any], str, str]:
    run_argv = list(argv)
    if (
        allow_unprivileged
        and _REAL_GETEUID() != 0
        and any(tok in _IDENTITY_SUBCOMMANDS for tok in run_argv)
        and "--allow-unprivileged" not in run_argv
    ):
        run_argv.append("--allow-unprivileged")
    run_env = dict(os.environ if env is None else env)
    run_env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", str(_INSTALL_SCRIPT), *run_argv],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=run_env,
        check=False,
    )
    doc = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, doc, proc.stdout, proc.stderr


def _seed_station_db(db_path: Path, station_id: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute(
            "INSERT INTO settings (section, value) VALUES ('station', ?)",
            (json.dumps({"id": station_id, "name": "Test Station"}),),
        )
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------------------
# R1: Identity commands & secret handling
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR1IdentityCommands:
    """R1: init-identity, set-gateway-login, set-fleet, set-network-helper."""

    def test_init_identity_generates_uuidv7_and_encryption_key_and_is_idempotent(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()

        rc1, doc1, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc1 == 0, doc1
        assert doc1["ok"] is True
        assert doc1["command"] == "init-identity"
        assert doc1["changed"] is True
        assert doc1["station_id_created"] is True
        assert doc1["station_id_source"] == "generated"
        assert doc1["encryption_key_created"] is True

        parsed = uuid.UUID(doc1["station_id"])
        assert parsed.version == 7

        sid_path = root / "etc" / "silvasonic" / "station-id"
        enc_path = root / "etc" / "silvasonic" / "credentials" / "encryption-key"
        cred_dir = root / "etc" / "silvasonic" / "credentials"
        assert sid_path.read_text(encoding="utf-8") == f"{doc1['station_id']}\n"
        assert (sid_path.stat().st_mode & 0o777) == 0o644
        assert (cred_dir.stat().st_mode & 0o777) == 0o700
        assert (enc_path.stat().st_mode & 0o777) == 0o600
        orig_key = enc_path.read_bytes()
        assert len(orig_key) == 44

        # Second invocation is idempotent and preserves both files byte-for-byte.
        rc2, doc2, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc2 == 0, doc2
        assert doc2["changed"] is False
        assert doc2["station_id"] == doc1["station_id"]
        assert doc2["station_id_created"] is False
        assert doc2["station_id_source"] == "existing"
        assert doc2["encryption_key_created"] is False
        assert enc_path.read_bytes() == orig_key

    def test_init_identity_adopts_station_id_from_existing_database(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        db_id = "01941234-abcd-7ef0-8000-112233445566"
        _seed_station_db(root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db", db_id)

        # Conflicting --station-id against existing DB is refused without writing station-id.
        rc_bad, doc_bad, _, _ = _run_cli(
            [
                "--root",
                str(root),
                "init-identity",
                "--station-id",
                "01941234-abcd-7ef0-8000-999999999999",
            ]
        )
        assert rc_bad == 3, doc_bad
        assert not (root / "etc" / "silvasonic" / "station-id").exists()

        # Without conflicting argument, init-identity adopts the DB's station id.
        rc, doc, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc == 0, doc
        assert doc["station_id"] == db_id
        assert doc["station_id_source"] == "database"
        assert (root / "etc" / "silvasonic" / "station-id").read_text(encoding="utf-8") == (
            f"{db_id}\n"
        )

    def test_init_identity_accepts_explicit_station_id_and_refuses_changing_existing(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        id_a = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
        id_b = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"

        rc1, doc1, _, _ = _run_cli(["--root", str(root), "init-identity", "--station-id", id_a])
        assert rc1 == 0, doc1
        assert doc1["station_id"] == id_a
        assert doc1["station_id_source"] == "argument"

        # Same id succeeds idempotently.
        rc_same, doc_same, _, _ = _run_cli(
            ["--root", str(root), "init-identity", "--station-id", id_a]
        )
        assert rc_same == 0, doc_same
        assert doc_same["changed"] is False

        # Different id is refused (R8) and existing file stays unchanged.
        rc_diff, doc_diff, _, _ = _run_cli(
            ["--root", str(root), "init-identity", "--station-id", id_b]
        )
        assert rc_diff == 3, doc_diff
        assert doc_diff["ok"] is False
        assert (root / "etc" / "silvasonic" / "station-id").read_text(encoding="utf-8") == (
            f"{id_a}\n"
        )

    def test_set_gateway_login_from_stdin_hashes_bcrypt_and_preserves_address(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        secret_pw = "Correct-Horse-Battery-42!"

        rc1, doc1, _, _ = _run_cli(
            [
                "--root",
                str(root),
                "set-gateway-login",
                "--user",
                "operator",
                "--address",
                ":8080",
                "--password-stdin",
            ],
            stdin_text=f"{secret_pw}\n",
        )
        assert rc1 == 0, doc1
        assert doc1["ok"] is True
        assert doc1["gateway_user"] == "operator"
        assert doc1["gateway_address"] == ":8080"

        gw_path = root / "etc" / "silvasonic" / "gateway.env"
        assert (gw_path.stat().st_mode & 0o777) == 0o600
        lines = dict(
            line.split("=", 1) for line in gw_path.read_text(encoding="utf-8").splitlines()
        )
        assert lines["SILVASONIC_GATEWAY_USER"] == "operator"
        assert lines["SILVASONIC_GATEWAY_ADDRESS"] == ":8080"
        pw_hash = lines["SILVASONIC_GATEWAY_PASSWORD_HASH"]
        assert not pw_hash.startswith(("'", '"'))
        assert pw_hash.startswith("$2b$")
        assert _verify_bcrypt_with_libcrypt(secret_pw, pw_hash)

        # Rotate password without --address -> preserves existing SILVASONIC_GATEWAY_ADDRESS.
        new_pw = "Rotated-Secret-99!"
        rc2, doc2, _, _ = _run_cli(
            ["--root", str(root), "set-gateway-login", "--user", "operator", "--password-stdin"],
            stdin_text=f"{new_pw}\n",
        )
        assert rc2 == 0, doc2
        lines2 = dict(
            line.split("=", 1) for line in gw_path.read_text(encoding="utf-8").splitlines()
        )
        assert lines2["SILVASONIC_GATEWAY_ADDRESS"] == ":8080"
        assert _verify_bcrypt_with_libcrypt(new_pw, lines2["SILVASONIC_GATEWAY_PASSWORD_HASH"])

        # Empty password or >72-byte password is refused (exit 3).
        rc_empty, _, _, _ = _run_cli(
            ["--root", str(root), "set-gateway-login", "--password-stdin"],
            stdin_text="\n",
        )
        assert rc_empty == 3
        rc_long, _, _, _ = _run_cli(
            ["--root", str(root), "set-gateway-login", "--password-stdin"],
            stdin_text=("x" * 73) + "\n",
        )
        assert rc_long == 3

    def test_secret_cli_arguments_are_rejected(self, tmp_path: Path) -> None:
        """R1: secrets come from stdin or a prompt, never from a CLI argument."""
        root = tmp_path / "root"
        root.mkdir()

        for bad_argv in (
            ["--root", str(root), "set-gateway-login", "--password", "nope"],
            ["--root", str(root), "set-gateway-login", "--password-hash", "$2b$12$nope"],
            [
                "--root",
                str(root),
                "set-fleet",
                "--url",
                "https://fleet.example.invalid",
                "--token",
                "sft_nope",
            ],
        ):
            rc, doc, _, _ = _run_cli(bad_argv)
            assert rc == 2, (bad_argv, doc)
            assert doc["ok"] is False

    def test_set_fleet_writes_token_and_env_validates_and_disables(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        token = "sft_test_token_abcdef123456"

        # Public http:// without --allow-http (and even with --allow-http) is refused.
        rc_http, doc_http, _, _ = _run_cli(
            [
                "--root",
                str(root),
                "set-fleet",
                "--url",
                "http://fleet.example.invalid",
                "--allow-http",
                "--token-stdin",
            ],
            stdin_text=f"{token}\n",
        )
        assert rc_http == 3, doc_http

        # Non-sft_ token is refused without echoing the secret.
        bad_tok = "wrong_prefix_SECRET_98765"
        rc_tok, doc_tok, out_tok, err_tok = _run_cli(
            [
                "--root",
                str(root),
                "set-fleet",
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text=f"{bad_tok}\n",
        )
        assert rc_tok == 3, doc_tok
        assert bad_tok not in out_tok
        assert bad_tok not in err_tok

        # Valid https:// fleet config writes credentials/fleet-token (0600) and fleet.env (0640).
        rc_ok, doc_ok, _, _ = _run_cli(
            [
                "--root",
                str(root),
                "set-fleet",
                "--url",
                "https://fleet.example.invalid/",
                "--report-interval",
                "120",
                "--token-stdin",
            ],
            stdin_text=f"{token}\n",
        )
        assert rc_ok == 0, doc_ok
        assert doc_ok["enabled"] is True
        assert doc_ok["fleet_url"] == "https://fleet.example.invalid"

        tok_path = root / "etc" / "silvasonic" / "credentials" / "fleet-token"
        env_path = root / "etc" / "silvasonic" / "fleet.env"
        assert (tok_path.stat().st_mode & 0o777) == 0o600
        assert tok_path.read_text(encoding="utf-8") == f"{token}\n"
        assert (env_path.stat().st_mode & 0o777) == 0o640
        env_text = env_path.read_text(encoding="utf-8")
        assert "SILVASONIC_FLEET_URL=https://fleet.example.invalid\n" in env_text
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=120\n" in env_text
        assert token not in env_text

        # --disable removes fleet.env and credentials/fleet-token.
        rc_off, doc_off, _, _ = _run_cli(["--root", str(root), "set-fleet", "--disable"])
        assert rc_off == 0, doc_off
        assert doc_off["enabled"] is False
        assert not env_path.exists()
        assert not tok_path.exists()

    def test_set_network_helper_on_and_off_toggles_marker(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        marker = root / "etc" / "silvasonic" / "network-helper.enabled"

        rc_on, doc_on, _, _ = _run_cli(["--root", str(root), "set-network-helper", "on"])
        assert rc_on == 0, doc_on
        assert doc_on["changed"] is True
        assert doc_on["enabled"] is True
        assert marker.is_file()
        assert (marker.stat().st_mode & 0o777) == 0o644

        rc_on2, doc_on2, _, _ = _run_cli(["--root", str(root), "set-network-helper", "on"])
        assert rc_on2 == 0, doc_on2
        assert doc_on2["changed"] is False

        rc_off, doc_off, _, _ = _run_cli(["--root", str(root), "set-network-helper", "off"])
        assert rc_off == 0, doc_off
        assert doc_off["changed"] is True
        assert doc_off["enabled"] is False
        assert not marker.exists()

        rc_off2, doc_off2, _, _ = _run_cli(["--root", str(root), "set-network-helper", "off"])
        assert rc_off2 == 0, doc_off2
        assert doc_off2["changed"] is False

    def test_secrets_never_appear_in_any_output_or_non_secret_file(self, tmp_path: Path) -> None:
        """R1: search all stdout, stderr, JSON, and non-secret files for every secret."""
        root = tmp_path / "root"
        root.mkdir()
        gw_secret = "UltraSecretGwPassword-789!"
        fleet_secret = "sft_UltraSecretFleetToken987654321"

        outputs: list[str] = []

        rc1, _, out1, err1 = _run_cli(["--root", str(root), "init-identity"])
        assert rc1 == 0
        outputs.extend([out1, err1])

        rc2, _, out2, err2 = _run_cli(
            ["--root", str(root), "set-gateway-login", "--user", "admin", "--password-stdin"],
            stdin_text=f"{gw_secret}\n",
        )
        assert rc2 == 0
        outputs.extend([out2, err2])

        rc3, _, out3, err3 = _run_cli(
            [
                "--root",
                str(root),
                "set-fleet",
                "--url",
                "http://127.0.0.1:9000",
                "--allow-http",
                "--token-stdin",
            ],
            stdin_text=f"{fleet_secret}\n",
        )
        assert rc3 == 0
        outputs.extend([out3, err3])

        # Also trigger an error path after secrets are on disk.
        rc4, _, out4, err4 = _run_cli(
            ["--root", str(root), "set-gateway-login", "--user", "bad user", "--password-stdin"],
            stdin_text=f"{gw_secret}\n",
        )
        assert rc4 == 3
        outputs.extend([out4, err4])

        enc_key = (
            (root / "etc" / "silvasonic" / "credentials" / "encryption-key")
            .read_text(encoding="utf-8")
            .strip()
        )
        gw_lines = dict(
            line.split("=", 1)
            for line in (root / "etc" / "silvasonic" / "gateway.env")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        gw_hash = gw_lines["SILVASONIC_GATEWAY_PASSWORD_HASH"]

        all_secrets = [gw_secret, gw_hash, enc_key, fleet_secret]
        combined_output = "\n".join(outputs)
        for secret in all_secrets:
            assert len(secret) >= 8
            assert secret not in combined_output

        # Non-secret files under /etc/silvasonic must hold none of the secrets.
        for non_secret in (
            root / "etc" / "silvasonic" / "station-id",
            root / "etc" / "silvasonic" / "fleet.env",
        ):
            text = non_secret.read_text(encoding="utf-8")
            for secret in all_secrets:
                assert secret not in text


# ---------------------------------------------------------------------------
# R3: Atomic writes with owner and mode set before rename
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR3AtomicIdentityWrites:
    """R3: every write under /etc/silvasonic sets owner and mode before os.replace."""

    def test_every_identity_write_sets_owner_and_mode_before_rename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        identity_dir = tmp_path / "identity"
        events: list[tuple[Any, ...]] = []

        real_open = os.open
        real_fchmod = os.fchmod
        real_replace = os.replace

        def spy_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, *args, **kwargs)
            p_str = os.fspath(path)
            if p_str.startswith(str(identity_dir)):
                events.append(("open", fd, p_str, flags, mode))
            return fd

        def spy_fchmod(fd: int, mode: int) -> None:
            events.append(("fchmod", fd, mode))
            real_fchmod(fd, mode)

        def spy_fchown(fd: int, uid: int, gid: int) -> None:
            events.append(("fchown", fd, uid, gid))

        def spy_chown(path: Any, uid: int, gid: int) -> None:
            events.append(("chown", os.fspath(path), uid, gid))

        def spy_replace(src: Any, dst: Any) -> None:
            events.append(("replace", os.fspath(src), os.fspath(dst)))
            real_replace(src, dst)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "open", spy_open)
        monkeypatch.setattr(os, "fchmod", spy_fchmod)
        monkeypatch.setattr(os, "fchown", spy_fchown)
        monkeypatch.setattr(os, "chown", spy_chown)
        monkeypatch.setattr(os, "replace", spy_replace)

        inst.init_identity(identity_dir)
        inst.set_gateway_login(identity_dir, password="AtomicPassword-1!", user="admin")
        inst.set_fleet(
            identity_dir,
            url="https://fleet.example.invalid",
            token="sft_atomic_fleet_token_12345",
        )
        inst.set_network_helper(identity_dir, enabled=True)

        expected_targets: dict[str, tuple[int, int, int]] = {
            str(identity_dir / "station-id"): (0o644, 0, 0),
            str(identity_dir / "credentials" / "encryption-key"): (0o600, 0, 0),
            str(identity_dir / "gateway.env"): (0o600, 0, 0),
            str(identity_dir / "credentials" / "fleet-token"): (0o600, 0, 0),
            str(identity_dir / "fleet.env"): (0o640, 0, 450),
            str(identity_dir / "network-helper.enabled"): (0o644, 0, 0),
        }

        replaces = {
            ev[2]: (idx, ev[1])
            for idx, ev in enumerate(events)
            if ev[0] == "replace" and ev[2] in expected_targets
        }
        assert set(replaces) == set(expected_targets)

        for dst, (exp_mode, exp_uid, exp_gid) in expected_targets.items():
            rep_idx, src = replaces[dst]
            assert src != dst
            open_ev = next(
                (i, ev) for i, ev in enumerate(events[:rep_idx]) if ev[0] == "open" and ev[2] == src
            )
            open_idx, (_, fd, _, flags, open_mode) = open_ev
            assert flags & os.O_CREAT
            assert flags & os.O_EXCL
            assert flags & os.O_NOFOLLOW
            assert open_mode == exp_mode

            fchmod_evs = [
                ev for ev in events[open_idx:rep_idx] if ev[0] == "fchmod" and ev[1] == fd
            ]
            fchown_evs = [
                ev for ev in events[open_idx:rep_idx] if ev[0] == "fchown" and ev[1] == fd
            ]
            assert any(ev[2] == exp_mode for ev in fchmod_evs), (dst, fchmod_evs)
            assert any((ev[2], ev[3]) == (exp_uid, exp_gid) for ev in fchown_evs), (
                dst,
                fchown_evs,
            )

        # No stray temp files left behind.
        for p in identity_dir.rglob(".*"):
            raise AssertionError(f"stray temporary file left behind: {p}")


# ---------------------------------------------------------------------------
# R8: Mounted offline tree (--root, --identity-dir, and direct Python import)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestR8OfflineMountedTree:
    """R8: every R1 command works offline without systemctl or workstation NSS lookup."""

    @staticmethod
    @contextlib.contextmanager
    def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> Any:
        def _no_subproc(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("subprocess execution is forbidden in offline writers (R8, L5)")

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "run", _no_subproc)
            mp.setattr(subprocess, "Popen", _no_subproc)
            yield

    @staticmethod
    def _forbid_workstation_accounts_and_tools(inst: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("workstation account lookup is forbidden in offline mode (R8)")

        def _no_tool(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("external command / systemctl is forbidden in offline mode (R8)")

        monkeypatch.setattr(pwd, "getpwuid", _boom)
        monkeypatch.setattr(pwd, "getpwnam", _boom)
        monkeypatch.setattr(grp, "getgrgid", _boom)
        monkeypatch.setattr(grp, "getgrnam", _boom)
        monkeypatch.setattr(inst, "_run_tool", _no_tool)
        monkeypatch.setattr(inst, "_is_systemd_unit_active", _no_tool)

    def test_r8_init_identity_on_mounted_data_partition_and_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        self._forbid_workstation_accounts_and_tools(inst, monkeypatch)
        chowns: dict[str, tuple[int, int]] = {}
        real_fchown = os.fchown

        def _cap_fchown(fd: int, uid: int, gid: int) -> None:
            _ = real_fchown
            chowns[f"fd:{fd}"] = (uid, gid)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "fchown", _cap_fchown)
        monkeypatch.setattr(os, "chown", lambda p, u, g: chowns.__setitem__(os.fspath(p), (u, g)))

        # 1. Mounted data partition (<data>/identity) via direct importable writer.
        data_identity = tmp_path / "mnt-data" / "identity"
        explicit_id = "01941234-abcd-7ef0-8000-1234567890ab"
        with self._forbid_subprocesses(monkeypatch):
            res = inst.init_identity(data_identity, station_id=explicit_id)
        assert res["station_id"] == explicit_id
        assert (data_identity / "station-id").read_text(encoding="utf-8") == f"{explicit_id}\n"
        assert (data_identity / "credentials" / "encryption-key").is_file()
        assert (data_identity / "credentials").stat().st_mode & 0o777 == 0o700
        assert (data_identity / "credentials" / "encryption-key").stat().st_mode & 0o777 == 0o600
        assert all(pair == (0, 0) for pair in chowns.values())

        # 2. Mounted data partition via CLI --identity-dir with empty PATH.
        (tmp_path / "mnt-data-cli").mkdir()
        data_identity_cli = tmp_path / "mnt-data-cli" / "identity"
        rc, doc, _, _ = _run_cli(
            [
                "init-identity",
                "--identity-dir",
                str(data_identity_cli),
                "--station-id",
                explicit_id,
            ],
            env={"PATH": ""},
        )
        assert rc == 0, doc
        assert doc["station_id"] == explicit_id
        assert (data_identity_cli / "station-id").is_file()

        # 3. Tarball station --root with empty PATH.
        mounted_root = tmp_path / "mnt-root"
        mounted_root.mkdir()
        rc_r, doc_r, _, _ = _run_cli(
            ["--root", str(mounted_root), "init-identity", "--station-id", explicit_id],
            env={"PATH": ""},
        )
        assert rc_r == 0, doc_r
        assert (mounted_root / "etc" / "silvasonic" / "station-id").is_file()

        # 4. Explicit --root AND --identity-dir together is refused (exit 2).
        rc_both, doc_both, _, _ = _run_cli(
            [
                "--root",
                str(mounted_root),
                "init-identity",
                "--identity-dir",
                str(data_identity_cli),
            ],
            env={"PATH": ""},
        )
        assert rc_both == 2, doc_both

    def test_r8_set_gateway_login_on_mounted_data_partition_and_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        self._forbid_workstation_accounts_and_tools(inst, monkeypatch)
        owners_seen: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "fchown", lambda _fd, u, g: owners_seen.append((u, g)))
        monkeypatch.setattr(os, "chown", lambda _p, u, g: owners_seen.append((u, g)))

        data_identity = tmp_path / "mnt-data" / "identity"
        with self._forbid_subprocesses(monkeypatch):
            res = inst.set_gateway_login(
                data_identity, password="MountedPassword-1!", user="station"
            )
        assert res["ok"] is True
        gw = data_identity / "gateway.env"
        assert (gw.stat().st_mode & 0o777) == 0o600
        assert (0, 0) in owners_seen

        # CLI --identity-dir with empty PATH.
        (tmp_path / "mnt-data-cli").mkdir()
        data_identity_cli = tmp_path / "mnt-data-cli" / "identity"
        rc, doc, _, _ = _run_cli(
            [
                "set-gateway-login",
                "--identity-dir",
                str(data_identity_cli),
                "--user",
                "admin",
                "--password-stdin",
            ],
            stdin_text="CliMountedPw-2!\n",
            env={"PATH": ""},
        )
        assert rc == 0, doc
        assert (data_identity_cli / "gateway.env").is_file()

    def test_r8_set_fleet_uses_fixed_sysusers_gid_450_without_nss_lookup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        self._forbid_workstation_accounts_and_tools(inst, monkeypatch)
        # Confirm fixed UID/GID 450 comes from deploy/native/sysusers/silvasonic.conf.
        assert "u silvasonic 450 " in _SYSUSERS_CONF.read_text(encoding="utf-8")

        fd_to_path: dict[int, str] = {}
        file_owners: dict[str, tuple[int, int]] = {}
        real_open = os.open
        real_replace = os.replace

        def _cap_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, *args, **kwargs)
            fd_to_path[fd] = os.fspath(path)
            return fd

        def _cap_fchown(fd: int, uid: int, gid: int) -> None:
            if fd in fd_to_path:
                file_owners[fd_to_path[fd]] = (uid, gid)

        def _cap_replace(src: Any, dst: Any) -> None:
            s, d = os.fspath(src), os.fspath(dst)
            if s in file_owners:
                file_owners[d] = file_owners.pop(s)
            real_replace(src, dst)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "open", _cap_open)
        monkeypatch.setattr(os, "fchown", _cap_fchown)
        monkeypatch.setattr(os, "chown", lambda _p, _u, _g: None)
        monkeypatch.setattr(os, "replace", _cap_replace)

        data_identity = tmp_path / "mnt-data" / "identity"
        with self._forbid_subprocesses(monkeypatch):
            res = inst.set_fleet(
                data_identity,
                url="https://fleet.example.invalid",
                token="sft_offline_fleet_token_1234",
            )
        assert res["ok"] is True
        assert file_owners[str(data_identity / "credentials" / "fleet-token")] == (0, 0)
        assert file_owners[str(data_identity / "fleet.env")] == (0, 450)
        assert (data_identity / "credentials" / "fleet-token").stat().st_mode & 0o777 == 0o600
        assert (data_identity / "fleet.env").stat().st_mode & 0o777 == 0o640

        # CLI --identity-dir with empty PATH.
        (tmp_path / "mnt-data-cli").mkdir()
        data_identity_cli = tmp_path / "mnt-data-cli" / "identity"
        rc, doc, _, _ = _run_cli(
            [
                "set-fleet",
                "--identity-dir",
                str(data_identity_cli),
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text="sft_cli_offline_token_1234\n",
            env={"PATH": ""},
        )
        assert rc == 0, doc
        assert (data_identity_cli / "fleet.env").is_file()
        assert (data_identity_cli / "credentials" / "fleet-token").is_file()

    def test_r8_set_network_helper_on_mounted_data_partition_and_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        self._forbid_workstation_accounts_and_tools(inst, monkeypatch)
        owners_seen: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "fchown", lambda _fd, u, g: owners_seen.append((u, g)))
        monkeypatch.setattr(os, "chown", lambda _p, u, g: owners_seen.append((u, g)))

        data_identity = tmp_path / "mnt-data" / "identity"
        with self._forbid_subprocesses(monkeypatch):
            res_on = inst.set_network_helper(data_identity, enabled=True)
        assert res_on["enabled"] is True
        assert (data_identity / "network-helper.enabled").stat().st_mode & 0o777 == 0o644
        assert (0, 0) in owners_seen

        with self._forbid_subprocesses(monkeypatch):
            res_off = inst.set_network_helper(data_identity, enabled=False)
        assert res_off["enabled"] is False
        assert not (data_identity / "network-helper.enabled").exists()

        # CLI --identity-dir with empty PATH.
        rc, doc, _, _ = _run_cli(
            ["set-network-helper", "on", "--identity-dir", str(data_identity)],
            env={"PATH": ""},
        )
        assert rc == 0, doc
        assert (data_identity / "network-helper.enabled").is_file()


# ---------------------------------------------------------------------------
# R4: One-time move of network helper enablement to marker + rollback
# ---------------------------------------------------------------------------


_PRE_P4_TARGET = (
    "[Unit]\n"
    "Description=Silvasonic Station Services\n"
    "Wants=silvasonic-controller.service silvasonic-processor.service "
    "silvasonic-api.service silvasonic-birdnet.service silvasonic-bats.service "
    "silvasonic-fleet-agent.service\n\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)

_PRE_P4_HELPER = (
    "[Unit]\n"
    "Description=Silvasonic Network Helper Daemon\n"
    "PartOf=silvasonic.target\n"
    "RequiresMountsFor=/var/lib/silvasonic /etc/silvasonic\n\n"
    "[Service]\n"
    "Type=notify\n"
    "User=root\n"
    "Group=root\n"
    "ExecStart=/opt/silvasonic/current/venv/bin/python -m silvasonic.network_helper\n\n"
    "[Install]\n"
    "WantedBy=silvasonic.target\n"
)


@pytest.mark.unit
class TestR4NetworkHelperEnablementMove:
    """R4: one-time move of helper link -> marker after verification, and rollback."""

    def _build_pre_p4_and_p4_tarballs(self, s2: Any, tmp_path: Path) -> tuple[Path, str, Path, str]:
        pre_tb, pre_id = s2._build_stage2_tarball(
            tmp_path / "tb-pre",
            version="0.13.0",
            commit="a" * 40,
            extra_files={
                "deploy/native/stage2/systemd/silvasonic.target": (
                    _PRE_P4_TARGET.encode("utf-8"),
                    False,
                ),
                "deploy/native/stage2/systemd/silvasonic-network-helper.service": (
                    _PRE_P4_HELPER.encode("utf-8"),
                    False,
                ),
            },
        )
        p4_tb, p4_id = s2._build_stage2_tarball(
            tmp_path / "tb-p4",
            version="0.14.0",
            commit="b" * 40,
        )
        return pre_tb, pre_id, p4_tb, p4_id

    def test_r4_move_happens_after_verification_and_rollback_restores_link(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        pre_tb, pre_id, p4_tb, p4_id = self._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        # 1. Install pre-P4 release and plant the legacy enablement symlink.
        rc1, out1 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(pre_tb)]
        )
        assert rc1 == 0, out1
        assert out1["release_id"] == pre_id

        wants_dir = root / "etc" / "systemd" / "system" / "silvasonic.target.wants"
        wants_dir.mkdir(parents=True, exist_ok=True)
        legacy_link = wants_dir / "silvasonic-network-helper.service"
        legacy_link.symlink_to("/etc/systemd/system/silvasonic-network-helper.service")
        marker = root / "etc" / "silvasonic" / "network-helper.enabled"
        assert not marker.exists()

        # 2. Upgrade to P4 release: marker is created, legacy link removed AFTER verification.
        rc2, out2 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc2 == 0, out2
        assert out2["release_id"] == p4_id
        assert marker.is_file()
        assert (marker.stat().st_mode & 0o777) == 0o644
        assert not legacy_link.exists() and not legacy_link.is_symlink()
        assert out2.get("network_helper_link_migrated") is True
        # Also verify station-id was created during P4 Stage 2 install.
        assert (root / "etc" / "silvasonic" / "station-id").is_file()

        # 3. Roll back to pre-P4 release: legacy enablement link is put back!
        rc3, out3 = s2._run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc3 == 0, out3
        assert out3["current"] == pre_id
        assert legacy_link.is_symlink()
        assert os.readlink(legacy_link) == "/etc/systemd/system/silvasonic-network-helper.service"
        assert out3.get("network_helper_link_restored") is True

        # 4. Second update back to P4 moves the link to the marker again cleanly.
        rc4, out4 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc4 == 0, out4
        assert marker.is_file()
        assert not legacy_link.exists() and not legacy_link.is_symlink()

        # 5. If operator disables helper on P4 before rolling back, link is NOT put back.
        rc_off, out_off = s2._run_installer(
            bin_dir, ["--root", str(root), "set-network-helper", "off"]
        )
        assert rc_off == 0, out_off
        assert not marker.exists()
        rc5, out5 = s2._run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc5 == 0, out5
        assert not legacy_link.exists() and not legacy_link.is_symlink()

    def test_r4_failed_verification_rollback_keeps_legacy_link_in_place(
        self, tmp_path: Path
    ) -> None:
        """If post-switch verification fails, rollback returns with legacy link intact."""
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        pre_tb, pre_id, p4_tb, _p4_id = self._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        rc1, out1 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(pre_tb)]
        )
        assert rc1 == 0, out1

        wants_dir = root / "etc" / "systemd" / "system" / "silvasonic.target.wants"
        wants_dir.mkdir(parents=True, exist_ok=True)
        legacy_link = wants_dir / "silvasonic-network-helper.service"
        legacy_link.symlink_to("/etc/systemd/system/silvasonic-network-helper.service")
        marker = root / "etc" / "silvasonic" / "network-helper.enabled"

        # Fail the first `restart silvasonic.target` (verification fails -> automatic rollback),
        # while the subsequent rollback restart succeeds cleanly.
        bin_dir2, _log2, _state2 = s2._install_fake_tools(
            tmp_path / "fail-tools",
            root=root,
            fail_once_systemctl_cmd={"restart silvasonic.target": (1, "simulated verify failure")},
        )

        rc2, out2 = s2._run_installer(
            bin_dir2, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc2 != 0, out2
        assert out2.get("rolled_back") is True
        assert (root / "opt" / "silvasonic" / "current").readlink().name == pre_id
        # Legacy enablement link was NEVER removed, and newly-created marker was rolled back.
        assert legacy_link.is_symlink()
        assert not marker.exists()


@pytest.mark.unit
class TestM1DatabaseAdoptionAndPreflight:
    """Review-1 M1: WAL DB adoption, unreadable/corrupt DB refusal, and station-id preflight."""

    def test_m1_init_identity_adopts_station_id_from_uncheckpointed_wal_database(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root-wal"
        db_dir = root / "var" / "lib" / "silvasonic" / "database"
        db_dir.mkdir(parents=True)
        db_path = db_dir / "silvasonic.db"
        expected_id = "01945555-aaaa-7bbb-8ccc-1234567890ef"

        # Create the schema, switch to WAL, disable autocheckpoint, and hold a reader so the
        # inserted station row lives strictly in silvasonic.db-wal (not the main db file).
        con = sqlite3.connect(db_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
        con.commit()
        reader = sqlite3.connect(db_path)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM settings").fetchall()
        con.execute(
            "INSERT INTO settings(section, value) VALUES (?, ?)",
            ("station", json.dumps({"id": expected_id, "name": "WAL Station"})),
        )
        con.commit()
        wal_path = db_dir / "silvasonic.db-wal"
        assert wal_path.is_file() and wal_path.stat().st_size > 0
        try:
            rc, doc, _out, _err = _run_cli(["--root", str(root), "init-identity"])
        finally:
            reader.close()
            con.close()

        assert rc == 0, doc
        assert doc["station_id_source"] == "database"
        assert doc["station_id"] == expected_id
        assert (root / "etc" / "silvasonic" / "station-id").read_text(
            encoding="utf-8"
        ).strip() == expected_id

    def test_m1_init_identity_refuses_corrupt_or_unreadable_existing_database(
        self, tmp_path: Path
    ) -> None:
        # Case A: existing file is not a valid SQLite database -> exit 3, no station-id written.
        root_corrupt = tmp_path / "root-corrupt"
        db_dir = root_corrupt / "var" / "lib" / "silvasonic" / "database"
        db_dir.mkdir(parents=True)
        (db_dir / "silvasonic.db").write_bytes(b"definitely not a sqlite database\n")

        rc, doc, _out, _err = _run_cli(["--root", str(root_corrupt), "init-identity"])
        assert rc == 3, doc
        assert doc.get("ok") is False
        assert not (root_corrupt / "etc" / "silvasonic" / "station-id").exists()

        # Case B: valid SQLite DB with non-UUID station.id -> exit 3, no station-id written.
        root_bad_uuid = tmp_path / "root-bad-uuid"
        db_dir_b = root_bad_uuid / "var" / "lib" / "silvasonic" / "database"
        db_dir_b.mkdir(parents=True)
        con = sqlite3.connect(db_dir_b / "silvasonic.db")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT INTO settings(section, value) VALUES (?, ?)",
            ("station", json.dumps({"id": "not-a-valid-uuid"})),
        )
        con.commit()
        con.close()

        rc_b, doc_b, _out, _err = _run_cli(["--root", str(root_bad_uuid), "init-identity"])
        assert rc_b == 3, doc_b
        assert doc_b.get("ok") is False
        assert not (root_bad_uuid / "etc" / "silvasonic" / "station-id").exists()

        # Case C: valid SQLite DB with empty settings table (pre-seed) -> generates UUID cleanly.
        root_empty = tmp_path / "root-empty-db"
        db_dir_c = root_empty / "var" / "lib" / "silvasonic" / "database"
        db_dir_c.mkdir(parents=True)
        con_c = sqlite3.connect(db_dir_c / "silvasonic.db")
        con_c.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
        con_c.commit()
        con_c.close()

        rc_c, doc_c, _out, _err = _run_cli(["--root", str(root_empty), "init-identity"])
        assert rc_c == 0, doc_c
        assert doc_c["station_id_source"] == "generated"
        assert (root_empty / "etc" / "silvasonic" / "station-id").is_file()

    def test_m1_install_preflights_corrupt_station_id_before_switch_or_migration(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        helper = TestR4NetworkHelperEnablementMove()
        pre_tb, pre_id, p4_tb, p4_id = helper._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        rc1, out1 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(pre_tb)]
        )
        assert rc1 == 0, out1

        # Plant a corrupt /etc/silvasonic/station-id before attempting upgrade to P4.
        sid_path = root / "etc" / "silvasonic" / "station-id"
        sid_path.write_text("corrupt-not-a-uuid\n", encoding="utf-8")

        rc2, out2 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc2 == 3, out2
        assert out2.get("ok") is False
        # Must fail at preflight — no rollback, no new release unpacked, current unchanged.
        assert "rolled_back" not in out2
        assert (root / "opt" / "silvasonic" / "current").readlink().name == pre_id
        assert not (root / "opt" / "silvasonic" / "releases" / p4_id).exists()


@pytest.mark.unit
class TestReview1LowFindingsL1ToL4:
    """Review-1 L1-L4: stale temp sweep, gateway user preservation, non-root owner honesty, L4."""

    def test_l1_atomic_write_sweeps_stale_dead_pid_temp_files(self, tmp_path: Path) -> None:
        inst = _load_install()
        identity_dir = tmp_path / "identity"
        identity_dir.mkdir()
        stale_tmp = identity_dir / ".gateway.env.tmp.999999999.deadbeefcafe"
        stale_tmp.write_text("partial interrupted write", encoding="utf-8")

        res = inst.set_gateway_login(
            identity_dir, password="SweepTempPassword-1!", allow_unprivileged=True
        )
        assert res["ok"] is True
        assert not stale_tmp.exists()

    def test_l2_password_rotation_without_user_preserves_existing_gateway_user(
        self, tmp_path: Path
    ) -> None:
        identity_dir = tmp_path / "identity"
        rc1, doc1, _, _ = _run_cli(
            [
                "set-gateway-login",
                "--identity-dir",
                str(identity_dir),
                "--user",
                "operator",
                "--address",
                ":8443",
                "--password-stdin",
            ],
            stdin_text="FirstOperatorPass-1!\n",
        )
        assert rc1 == 0, doc1
        assert doc1["gateway_user"] == "operator"

        # Rotate password without passing --user: must keep 'operator' (not reset to 'admin').
        rc2, doc2, _, _ = _run_cli(
            [
                "set-gateway-login",
                "--identity-dir",
                str(identity_dir),
                "--password-stdin",
            ],
            stdin_text="SecondOperatorPass-2!\n",
        )
        assert rc2 == 0, doc2
        assert doc2["gateway_user"] == "operator"
        assert doc2["gateway_address"] == ":8443"
        gw_text = (identity_dir / "gateway.env").read_text(encoding="utf-8")
        assert "SILVASONIC_GATEWAY_USER=operator" in gw_text
        assert "SILVASONIC_GATEWAY_ADDRESS=:8443" in gw_text

    def test_l3_non_root_identity_write_reports_skipped_ownership_honestly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Unprivileged CLI run: must report ownership_applied=False + warning, not claim gid=450.
        identity_dir = tmp_path / "identity-nonroot"
        rc, doc, _, _ = _run_cli(
            [
                "set-fleet",
                "--identity-dir",
                str(identity_dir),
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text="sft_NonRootOwnerCheck123456\n",
        )
        assert rc == 0, doc
        assert doc.get("ownership_applied") is False, doc
        warnings = doc.get("warnings", [])
        assert any("root" in w.lower() and "owner" in w.lower() for w in warnings), doc
        assert not any("(mode 0640, gid=450)" in a for a in doc.get("actions", [])), doc

        # Root in-process run: applies fchown and reports ownership_applied=True without warning.
        inst = _load_install()
        fchown_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "fchown", lambda _fd, u, g: fchown_calls.append((u, g)))
        monkeypatch.setattr(os, "chown", lambda _p, u, g: fchown_calls.append((u, g)))
        res_root = inst.set_fleet(
            tmp_path / "identity-root",
            url="https://fleet.example.invalid",
            token="sft_RootOwnerCheck12345678",
        )
        assert res_root.get("ownership_applied") is True, res_root
        assert not res_root.get("warnings"), res_root
        assert (0, 450) in fchown_calls

    def test_l4_rollback_removes_marker_so_disabling_on_older_release_stays_off_on_next_update(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        helper = TestR4NetworkHelperEnablementMove()
        pre_tb, pre_id, p4_tb, _p4_id = helper._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        # 1. Install pre-P4 with legacy enablement link.
        rc1, out1 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(pre_tb)]
        )
        assert rc1 == 0, out1
        wants_dir = root / "etc" / "systemd" / "system" / "silvasonic.target.wants"
        wants_dir.mkdir(parents=True, exist_ok=True)
        legacy_link = wants_dir / "silvasonic-network-helper.service"
        legacy_link.symlink_to("/etc/systemd/system/silvasonic-network-helper.service")
        marker = root / "etc" / "silvasonic" / "network-helper.enabled"

        # 2. Update to P4: link moves to marker.
        rc2, out2 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc2 == 0, out2
        assert marker.is_file()
        assert not legacy_link.is_symlink()

        # 3. Roll back to pre-P4: legacy link is restored AND marker is removed.
        rc3, out3 = s2._run_installer(bin_dir, ["--root", str(root), "rollback"])
        assert rc3 == 0, out3
        assert out3["current"] == pre_id
        assert legacy_link.is_symlink()
        assert not marker.exists()

        # 4. Operator disables helper on pre-P4 (`systemctl disable` removes only the link).
        legacy_link.unlink()

        # 5. Next update to P4 must NOT re-enable the helper!
        rc4, out4 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc4 == 0, out4
        assert not marker.exists()
        assert not legacy_link.is_symlink()


@pytest.mark.unit
class TestReview2FindingsM1M2L2:
    """Review-2 M1 (workstation root/non-root), M2 (--root CLI/gid), L2 (--identity-dir DB)."""

    def test_m1_workstation_offline_identity_command_succeeds_as_root_from_user_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        inst = _load_install()
        # Running as root directly from a non-root-owned developer checkout must succeed
        # for offline --identity-dir / --root identity commands (README workstation workflow).
        assert os.lstat(inst.__file__).st_uid != 0
        fchown_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "fchown", lambda _fd, u, g: fchown_calls.append((u, g)))
        monkeypatch.setattr(os, "chown", lambda _p, u, g: fchown_calls.append((u, g)))

        (tmp_path / "mnt-data").mkdir()
        data_identity = tmp_path / "mnt-data" / "identity"
        rc = inst.main(["init-identity", "--identity-dir", str(data_identity)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out.get("ok") is True
        assert out.get("ownership_applied") is True
        assert (0, 0) in fchown_calls

        # Live root '/' still refuses a non-root-owned install.py script!
        rc_live = inst.main(["init-identity"])
        out_live = json.loads(capsys.readouterr().out)
        assert rc_live == 3, out_live
        assert "writable by non-root" in out_live.get("error", "")

    def test_m1_non_root_identity_commands_refuse_without_allow_unprivileged(
        self, tmp_path: Path
    ) -> None:
        assert os.geteuid() != 0
        id_dir = tmp_path / "unpriv-identity"

        for argv, stdin_text in (
            (["init-identity", "--identity-dir", str(id_dir)], None),
            (
                ["set-gateway-login", "--identity-dir", str(id_dir), "--password-stdin"],
                "UnprivRefusedPass-1!\n",
            ),
            (
                [
                    "set-fleet",
                    "--identity-dir",
                    str(id_dir),
                    "--url",
                    "https://fleet.example.invalid",
                    "--token-stdin",
                ],
                "sft_UnprivRefusedToken1234\n",
            ),
            (["set-network-helper", "on", "--identity-dir", str(id_dir)], None),
        ):
            rc, doc, _, _ = _run_cli(argv, stdin_text=stdin_text, allow_unprivileged=False)
            assert rc == 3, (argv, doc)
            assert doc.get("ok") is False
            assert "sudo" in doc.get("error", "").lower() or "root" in doc.get("error", "").lower()
        assert not id_dir.exists()

        # With --allow-unprivileged, writes proceed and explicitly report ownership_applied=False.
        rc_ok, doc_ok, _, _ = _run_cli(
            [
                "set-fleet",
                "--identity-dir",
                str(id_dir),
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
                "--allow-unprivileged",
            ],
            stdin_text="sft_UnprivAllowedToken1234\n",
        )
        assert rc_ok == 0, doc_ok
        assert doc_ok.get("ownership_applied") is False
        assert doc_ok.get("warnings")

    def test_m2_all_four_commands_run_cli_on_root_tree_with_empty_path(
        self, tmp_path: Path
    ) -> None:
        mounted_root = tmp_path / "mnt-root"
        mounted_root.mkdir()
        explicit_id = "01941234-abcd-7ef0-8000-abcdef123456"

        rc1, doc1, _, _ = _run_cli(
            [
                "--root",
                str(mounted_root),
                "init-identity",
                "--station-id",
                explicit_id,
                "--allow-unprivileged",
            ],
            env={"PATH": ""},
        )
        assert rc1 == 0, doc1
        assert (mounted_root / "etc" / "silvasonic" / "station-id").is_file()

        rc2, doc2, _, _ = _run_cli(
            [
                "--root",
                str(mounted_root),
                "set-gateway-login",
                "--user",
                "admin",
                "--password-stdin",
                "--allow-unprivileged",
            ],
            stdin_text="RootEmptyPathPw-1!\n",
            env={"PATH": ""},
        )
        assert rc2 == 0, doc2
        assert doc2.get("service_restarted") is False
        assert (mounted_root / "etc" / "silvasonic" / "gateway.env").is_file()

        rc3, doc3, _, _ = _run_cli(
            [
                "--root",
                str(mounted_root),
                "set-fleet",
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
                "--allow-unprivileged",
            ],
            stdin_text="sft_RootEmptyPathToken1234\n",
            env={"PATH": ""},
        )
        assert rc3 == 0, doc3
        assert doc3.get("service_restarted") is False
        assert (mounted_root / "etc" / "silvasonic" / "fleet.env").is_file()

        rc4, doc4, _, _ = _run_cli(
            [
                "--root",
                str(mounted_root),
                "set-network-helper",
                "on",
                "--allow-unprivileged",
            ],
            env={"PATH": ""},
        )
        assert rc4 == 0, doc4
        assert doc4.get("service_action") is None
        assert (mounted_root / "etc" / "silvasonic" / "network-helper.enabled").is_file()

    def test_m2_cmd_set_fleet_resolves_group_from_sysusers_and_root_etc_group_without_nss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inst = _load_install()
        TestR8OfflineMountedTree._forbid_workstation_accounts_and_tools(inst, monkeypatch)

        fd_to_path: dict[int, str] = {}
        file_owners: dict[str, tuple[int, int]] = {}
        real_open = os.open
        real_replace = os.replace

        def _cap_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, *args, **kwargs)
            fd_to_path[fd] = os.fspath(path)
            return fd

        def _cap_fchown(fd: int, uid: int, gid: int) -> None:
            if fd in fd_to_path:
                file_owners[fd_to_path[fd]] = (uid, gid)

        def _cap_replace(src: Any, dst: Any) -> None:
            s, d = os.fspath(src), os.fspath(dst)
            if s in file_owners:
                file_owners[d] = file_owners.pop(s)
            real_replace(src, dst)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "open", _cap_open)
        monkeypatch.setattr(os, "fchown", _cap_fchown)
        monkeypatch.setattr(os, "chown", lambda _p, _u, _g: None)
        monkeypatch.setattr(os, "replace", _cap_replace)
        monkeypatch.setattr(
            inst,
            "_read_secret_from_stdin_or_prompt",
            lambda **_kw: "sft_CmdSetFleetGidTest1234",
        )
        parser = inst.build_parser()

        with TestR8OfflineMountedTree._forbid_subprocesses(monkeypatch):
            # (i) --identity-dir -> fixed 450 from sysusers/silvasonic.conf
            (tmp_path / "data-part").mkdir()
            id_dir = tmp_path / "data-part" / "identity"
            args_id = parser.parse_args(
                [
                    "set-fleet",
                    "--identity-dir",
                    str(id_dir),
                    "--url",
                    "https://fleet.example.invalid",
                    "--token-stdin",
                ]
            )
            res_id = inst.cmd_set_fleet(args_id)
            assert res_id["ok"] is True
            assert file_owners[str(id_dir / "fleet.env")] == (0, 450)
            assert file_owners[str(id_dir / "credentials" / "fleet-token")] == (0, 0)

            # (ii) --root without etc/group -> fixed 450 from sysusers/silvasonic.conf
            root_no_grp = tmp_path / "root-no-group"
            root_no_grp.mkdir()
            args_no_grp = parser.parse_args(
                [
                    "--root",
                    str(root_no_grp),
                    "set-fleet",
                    "--url",
                    "https://fleet.example.invalid",
                    "--token-stdin",
                ]
            )
            res_ng = inst.cmd_set_fleet(args_no_grp)
            assert res_ng["ok"] is True
            assert file_owners[str(root_no_grp / "etc" / "silvasonic" / "fleet.env")] == (0, 450)

            # (iii) --root with etc/group defining silvasonic GID 987 -> uses 987 without host NSS
            root_custom = tmp_path / "root-custom-group"
            (root_custom / "etc").mkdir(parents=True)
            (root_custom / "etc" / "group").write_text(
                "root:x:0:\nsilvasonic:x:987:\n", encoding="utf-8"
            )
            args_custom = parser.parse_args(
                [
                    "--root",
                    str(root_custom),
                    "set-fleet",
                    "--url",
                    "https://fleet.example.invalid",
                    "--token-stdin",
                ]
            )
            res_c = inst.cmd_set_fleet(args_custom)
            assert res_c["ok"] is True
            assert file_owners[str(root_custom / "etc" / "silvasonic" / "fleet.env")] == (0, 987)

    def test_l2_init_identity_with_identity_dir_adopts_sibling_and_explicit_database(
        self, tmp_path: Path
    ) -> None:
        # (i) Mounted data partition with <data>/identity beside <data>/silvasonic/database/
        data_mnt = tmp_path / "mnt-data"
        db_dir = data_mnt / "silvasonic" / "database"
        db_dir.mkdir(parents=True)
        expected_id = "01947777-1111-7222-8333-abcdef012345"
        con = sqlite3.connect(db_dir / "silvasonic.db")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT INTO settings(section, value) VALUES (?, ?)",
            ("station", json.dumps({"id": expected_id})),
        )
        con.commit()
        con.close()

        rc1, doc1, _, _ = _run_cli(
            [
                "init-identity",
                "--identity-dir",
                str(data_mnt / "identity"),
                "--allow-unprivileged",
            ]
        )
        assert rc1 == 0, doc1
        assert doc1["station_id_source"] == "database"
        assert doc1["station_id"] == expected_id

        # (ii) Explicit --database path works with any --identity-dir layout.
        other_id_dir = tmp_path / "custom-identity"
        rc2, doc2, _, _ = _run_cli(
            [
                "init-identity",
                "--identity-dir",
                str(other_id_dir),
                "--database",
                str(db_dir / "silvasonic.db"),
                "--allow-unprivileged",
            ]
        )
        assert rc2 == 0, doc2
        assert doc2["station_id_source"] == "database"
        assert doc2["station_id"] == expected_id


# ---------------------------------------------------------------------------
# abp4b R1 (L1): set-fleet preserves and validates SILVASONIC_FLEET_REPORT_INTERVAL_S
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bR1SetFleetReportInterval:
    """abp4b R1 (L1): set-fleet preserves valid interval, replaces on flag, refuses invalid."""

    @pytest.mark.parametrize("mode", ["root", "identity_dir"])
    def test_r1_preserves_and_replaces_report_interval_on_root_and_identity_dir(
        self, tmp_path: Path, mode: str
    ) -> None:
        if mode == "root":
            target = tmp_path / "root"
            target.mkdir()
            target_args = ["--root", str(target)]
            env_path = target / "etc" / "silvasonic" / "fleet.env"
            tok_path = target / "etc" / "silvasonic" / "credentials" / "fleet-token"
        else:
            mnt = tmp_path / "mnt-data"
            mnt.mkdir()
            id_dir = mnt / "identity"
            target_args = []
            env_path = id_dir / "fleet.env"
            tok_path = id_dir / "credentials" / "fleet-token"

        extra_target = ["--identity-dir", str(env_path.parent)] if mode == "identity_dir" else []

        # 1. Initial write with --report-interval 300.
        rc1, doc1, _, _ = _run_cli(
            [
                *target_args,
                "set-fleet",
                *extra_target,
                "--url",
                "https://fleet.example.invalid",
                "--report-interval",
                "300",
                "--token-stdin",
            ],
            stdin_text="sft_InitialToken1234567890\n",
        )
        assert rc1 == 0, doc1
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=300\n" in env_path.read_text(encoding="utf-8")

        # 2. Rotate token WITHOUT --report-interval -> keeps SILVASONIC_FLEET_REPORT_INTERVAL_S=300.
        rc2, doc2, _, _ = _run_cli(
            [
                *target_args,
                "set-fleet",
                *extra_target,
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text="sft_RotatedToken1234567890\n",
        )
        assert rc2 == 0, doc2
        env_text_2 = env_path.read_text(encoding="utf-8")
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=300\n" in env_text_2, env_text_2
        assert doc2["report_interval_s"] == 300.0
        assert tok_path.read_text(encoding="utf-8").strip() == "sft_RotatedToken1234567890"

        # 3. With --report-interval 180 -> replaces 300 with 180.
        rc3, doc3, _, _ = _run_cli(
            [
                *target_args,
                "set-fleet",
                *extra_target,
                "--url",
                "https://fleet.example.invalid",
                "--report-interval",
                "180",
                "--token-stdin",
            ],
            stdin_text="sft_ThirdToken123456789012\n",
        )
        assert rc3 == 0, doc3
        env_text_3 = env_path.read_text(encoding="utf-8")
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=180\n" in env_text_3, env_text_3
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=300" not in env_text_3
        assert doc3["report_interval_s"] == 180.0

    @pytest.mark.parametrize("mode", ["root", "identity_dir"])
    @pytest.mark.parametrize("bad_value", ["30", "0", "-10", "not-a-number", "nan", "inf", ""])
    def test_r1_refuses_invalid_existing_report_interval_without_writing_or_leaking_token(
        self, tmp_path: Path, mode: str, bad_value: str
    ) -> None:
        if mode == "root":
            target = tmp_path / "root"
            target.mkdir()
            target_args = ["--root", str(target)]
            id_dir = target / "etc" / "silvasonic"
            extra_target: list[str] = []
        else:
            mnt = tmp_path / "mnt-data"
            mnt.mkdir()
            id_dir = mnt / "identity"
            target_args = []
            extra_target = ["--identity-dir", str(id_dir)]

        cred_dir = id_dir / "credentials"
        cred_dir.mkdir(parents=True)
        env_path = id_dir / "fleet.env"
        tok_path = cred_dir / "fleet-token"
        old_token = "sft_ExistingOldSecretToken999"
        new_token = "sft_IncomingNewSecretToken888"
        orig_env = (
            "SILVASONIC_FLEET_URL=https://fleet.example.invalid\n"
            f"SILVASONIC_FLEET_REPORT_INTERVAL_S={bad_value}\n"
        )
        env_path.write_text(orig_env, encoding="utf-8")
        tok_path.write_text(f"{old_token}\n", encoding="utf-8")

        rc, doc, stdout, stderr = _run_cli(
            [
                *target_args,
                "set-fleet",
                *extra_target,
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text=f"{new_token}\n",
        )
        assert rc == 3, (bad_value, doc)
        assert doc.get("ok") is False
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S" in doc.get("error", ""), doc
        assert old_token not in stdout and old_token not in stderr
        assert new_token not in stdout and new_token not in stderr
        # Writes nothing: both files remain byte-for-byte unchanged.
        assert env_path.read_text(encoding="utf-8") == orig_env
        assert tok_path.read_text(encoding="utf-8") == f"{old_token}\n"

        # Passing an explicit valid --report-interval replaces the bad value cleanly.
        rc_fix, doc_fix, _, _ = _run_cli(
            [
                *target_args,
                "set-fleet",
                *extra_target,
                "--url",
                "https://fleet.example.invalid",
                "--report-interval",
                "240",
                "--token-stdin",
            ],
            stdin_text=f"{new_token}\n",
        )
        assert rc_fix == 0, doc_fix
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S=240\n" in env_path.read_text(encoding="utf-8")
        assert tok_path.read_text(encoding="utf-8") == f"{new_token}\n"


# ---------------------------------------------------------------------------
# abp4b R2 (L2): --identity-dir refuses missing parent directory
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bR2IdentityDirParent:
    """abp4b R2 (L2): --identity-dir refuses missing parent with exit 3; --root keeps behaviour."""

    def test_r2_all_four_commands_refuse_missing_parent_before_creating_anything(
        self, tmp_path: Path
    ) -> None:
        unmounted_base = tmp_path / "not-mounted"
        id_dir = unmounted_base / "data" / "identity"

        cases: list[tuple[list[str], str | None]] = [
            (["init-identity", "--identity-dir", str(id_dir)], None),
            (
                ["set-gateway-login", "--identity-dir", str(id_dir), "--password-stdin"],
                "UnmountedPass-1!\n",
            ),
            (
                [
                    "set-fleet",
                    "--identity-dir",
                    str(id_dir),
                    "--url",
                    "https://fleet.example.invalid",
                    "--token-stdin",
                ],
                "sft_UnmountedToken123456\n",
            ),
            (["set-fleet", "--identity-dir", str(id_dir), "--disable"], None),
            (["set-network-helper", "on", "--identity-dir", str(id_dir)], None),
            (["set-network-helper", "off", "--identity-dir", str(id_dir)], None),
        ]
        for argv, stdin_text in cases:
            rc, doc, _, _ = _run_cli(argv, stdin_text=stdin_text)
            assert rc == 3, (argv, doc)
            assert doc.get("ok") is False
            err_lower = doc.get("error", "").lower()
            assert "data partition" in err_lower and "not mounted" in err_lower, (argv, doc)
            assert not unmounted_base.exists(), (argv, "must not create missing ancestor")

        # Parent that is a regular file is also refused with exit 3.
        file_parent = tmp_path / "not-a-dir"
        file_parent.write_text("file\n", encoding="utf-8")
        rc_file, doc_file, _, _ = _run_cli(
            ["init-identity", "--identity-dir", str(file_parent / "identity")]
        )
        assert rc_file == 3, doc_file
        assert "not mounted" in doc_file.get("error", "").lower(), doc_file

    def test_r2_missing_leaf_identity_dir_is_created_and_root_keeps_behaviour(
        self, tmp_path: Path
    ) -> None:
        # 1. Existing parent with missing leaf --identity-dir succeeds for all four commands.
        mounted = tmp_path / "mounted-data"
        mounted.mkdir()

        id_init = mounted / "id-init"
        rc1, doc1, _, _ = _run_cli(["init-identity", "--identity-dir", str(id_init)])
        assert rc1 == 0, doc1
        assert (id_init / "station-id").is_file()

        id_gw = mounted / "id-gw"
        rc2, doc2, _, _ = _run_cli(
            ["set-gateway-login", "--identity-dir", str(id_gw), "--password-stdin"],
            stdin_text="LeafCreatePass-1!\n",
        )
        assert rc2 == 0, doc2
        assert (id_gw / "gateway.env").is_file()

        id_fl = mounted / "id-fl"
        rc3, doc3, _, _ = _run_cli(
            [
                "set-fleet",
                "--identity-dir",
                str(id_fl),
                "--url",
                "https://fleet.example.invalid",
                "--token-stdin",
            ],
            stdin_text="sft_LeafCreateToken12345\n",
        )
        assert rc3 == 0, doc3
        assert (id_fl / "fleet.env").is_file()

        id_nh = mounted / "id-nh"
        rc4, doc4, _, _ = _run_cli(["set-network-helper", "on", "--identity-dir", str(id_nh)])
        assert rc4 == 0, doc4
        assert (id_nh / "network-helper.enabled").is_file()

        # 2. --root with empty root directory (no etc/ yet) keeps creating etc/silvasonic.
        empty_root = tmp_path / "empty-root"
        empty_root.mkdir()
        rc_r1, doc_r1, _, _ = _run_cli(["--root", str(empty_root), "init-identity"])
        assert rc_r1 == 0, doc_r1
        assert (empty_root / "etc" / "silvasonic" / "station-id").is_file()

        empty_root2 = tmp_path / "empty-root-2"
        empty_root2.mkdir()
        rc_r2, doc_r2, _, _ = _run_cli(["--root", str(empty_root2), "set-network-helper", "on"])
        assert rc_r2 == 0, doc_r2
        assert (empty_root2 / "etc" / "silvasonic" / "network-helper.enabled").is_file()


# ---------------------------------------------------------------------------
# abp4b R3 (L3): station-id vs database mismatch detection (read-only, no sidecars)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bR3StationIdMismatch:
    """abp4b R3 (L3): init-identity refuses file vs database mismatch without mutating disk."""

    @staticmethod
    def _create_uncheckpointed_wal_without_shm(
        staging_dir: Path, target_db_dir: Path, station_id: str
    ) -> Path:
        """Create a WAL-mode DB whose station row lives only in -wal, copied without -shm."""
        staging_dir.mkdir(parents=True, exist_ok=True)
        src_db = staging_dir / "silvasonic.db"
        con = sqlite3.connect(src_db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
        con.commit()
        reader = sqlite3.connect(src_db)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM settings").fetchall()
        con.execute(
            "INSERT INTO settings(section, value) VALUES (?, ?)",
            ("station", json.dumps({"id": station_id, "name": "WAL Station"})),
        )
        con.commit()
        src_wal = staging_dir / "silvasonic.db-wal"
        assert src_wal.is_file() and src_wal.stat().st_size > 0
        target_db_dir.mkdir(parents=True, exist_ok=True)
        dst_db = target_db_dir / "silvasonic.db"
        dst_wal = target_db_dir / "silvasonic.db-wal"
        dst_db.write_bytes(src_db.read_bytes())
        dst_wal.write_bytes(src_wal.read_bytes())
        reader.close()
        con.close()
        assert sorted(p.name for p in target_db_dir.iterdir()) == [
            "silvasonic.db",
            "silvasonic.db-wal",
        ]
        return dst_db

    @pytest.mark.parametrize("mode", ["root", "identity_dir_sibling", "identity_dir_explicit_db"])
    def test_r3_init_identity_refuses_file_vs_database_mismatch_without_changing_anything(
        self, tmp_path: Path, mode: str
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        id_db = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"

        if mode == "root":
            root = tmp_path / "root"
            id_dir = root / "etc" / "silvasonic"
            db_dir = root / "var" / "lib" / "silvasonic" / "database"
            argv = ["--root", str(root), "init-identity"]
        elif mode == "identity_dir_sibling":
            mnt = tmp_path / "mnt-data"
            id_dir = mnt / "identity"
            db_dir = mnt / "silvasonic" / "database"
            argv = ["init-identity", "--identity-dir", str(id_dir)]
        else:
            mnt = tmp_path / "mnt-custom"
            id_dir = mnt / "identity"
            db_dir = tmp_path / "other-db"
            argv = [
                "init-identity",
                "--identity-dir",
                str(id_dir),
                "--database",
                str(db_dir / "silvasonic.db"),
            ]

        id_dir.mkdir(parents=True)
        sid_path = id_dir / "station-id"
        sid_path.write_text(f"{id_file}\n", encoding="utf-8")
        sid_path.chmod(0o644)
        db_path = db_dir / "silvasonic.db"
        _seed_station_db(db_path, id_db)
        before_db_files = sorted(p.name for p in db_dir.iterdir())

        rc, doc, _, _ = _run_cli(argv)
        assert rc == 3, (mode, doc)
        assert doc.get("ok") is False
        err = doc.get("error", "")
        assert id_file in err and id_db in err, (mode, doc)
        # Changes nothing: station-id untouched, encryption-key not created, no DB sidecars.
        assert sid_path.read_text(encoding="utf-8") == f"{id_file}\n"
        assert not (id_dir / "credentials" / "encryption-key").exists()
        assert sorted(p.name for p in db_dir.iterdir()) == before_db_files

    def test_r3_init_identity_reads_uncheckpointed_wal_without_creating_shm(
        self, tmp_path: Path
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        id_db = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
        root = tmp_path / "root-wal"
        id_dir = root / "etc" / "silvasonic"
        id_dir.mkdir(parents=True)
        sid_path = id_dir / "station-id"
        sid_path.write_text(f"{id_file}\n", encoding="utf-8")
        db_dir = root / "var" / "lib" / "silvasonic" / "database"
        self._create_uncheckpointed_wal_without_shm(tmp_path / "stage-wal", db_dir, id_db)

        rc_bad, doc_bad, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc_bad == 3, doc_bad
        err = doc_bad.get("error", "")
        assert id_file in err and id_db in err, doc_bad
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]
        assert not (id_dir / "credentials" / "encryption-key").exists()

        # When station-id matches the WAL database, succeeds without creating -shm.
        sid_path.write_text(f"{id_db}\n", encoding="utf-8")
        rc_ok, doc_ok, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc_ok == 0, doc_ok
        assert doc_ok["station_id"] == id_db
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]

    def test_r3_init_identity_allows_missing_empty_unmigrated_or_matching_database(
        self, tmp_path: Path
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-cccccccccccc"

        # 1. Missing database -> no mismatch.
        root_missing = tmp_path / "missing"
        (root_missing / "etc" / "silvasonic").mkdir(parents=True)
        (root_missing / "etc" / "silvasonic" / "station-id").write_text(
            f"{id_file}\n", encoding="utf-8"
        )
        rc1, doc1, _, _ = _run_cli(["--root", str(root_missing), "init-identity"])
        assert rc1 == 0, doc1
        assert doc1["station_id"] == id_file

        # 2. Empty (0-byte) database -> no mismatch, no sidecar created.
        root_empty = tmp_path / "empty"
        (root_empty / "etc" / "silvasonic").mkdir(parents=True)
        (root_empty / "etc" / "silvasonic" / "station-id").write_text(
            f"{id_file}\n", encoding="utf-8"
        )
        db_dir_empty = root_empty / "var" / "lib" / "silvasonic" / "database"
        db_dir_empty.mkdir(parents=True)
        (db_dir_empty / "silvasonic.db").write_bytes(b"")
        rc2, doc2, _, _ = _run_cli(["--root", str(root_empty), "init-identity"])
        assert rc2 == 0, doc2
        assert sorted(p.name for p in db_dir_empty.iterdir()) == ["silvasonic.db"]

        # 3. Valid SQLite database with no settings table (not yet migrated) -> no mismatch.
        root_unmig = tmp_path / "unmigrated"
        (root_unmig / "etc" / "silvasonic").mkdir(parents=True)
        (root_unmig / "etc" / "silvasonic" / "station-id").write_text(
            f"{id_file}\n", encoding="utf-8"
        )
        db_dir_unmig = root_unmig / "var" / "lib" / "silvasonic" / "database"
        db_dir_unmig.mkdir(parents=True)
        con = sqlite3.connect(db_dir_unmig / "silvasonic.db")
        con.execute("CREATE TABLE other_table (id INTEGER PRIMARY KEY)")
        con.commit()
        con.close()
        rc3, doc3, _, _ = _run_cli(["--root", str(root_unmig), "init-identity"])
        assert rc3 == 0, doc3
        assert sorted(p.name for p in db_dir_unmig.iterdir()) == ["silvasonic.db"]

        # 4. Matching database -> succeeds, no sidecar created.
        root_match = tmp_path / "matching"
        (root_match / "etc" / "silvasonic").mkdir(parents=True)
        (root_match / "etc" / "silvasonic" / "station-id").write_text(
            f"{id_file}\n", encoding="utf-8"
        )
        db_dir_match = root_match / "var" / "lib" / "silvasonic" / "database"
        _seed_station_db(db_dir_match / "silvasonic.db", id_file)
        rc4, doc4, _, _ = _run_cli(["--root", str(root_match), "init-identity"])
        assert rc4 == 0, doc4
        assert sorted(p.name for p in db_dir_match.iterdir()) == ["silvasonic.db"]


# ---------------------------------------------------------------------------
# abp4b R4 (L4): install --dry-run names every move step and writes nothing
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bR4DryRunMoveActions:
    """abp4b R4 (L4): install --dry-run lists move actions before move and none afterwards."""

    @staticmethod
    def _snapshot_tree(root: Path) -> list[tuple[str, str, bytes]]:
        entries: list[tuple[str, str, bytes]] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            rel_dir = cur.relative_to(root).as_posix()
            entries.append((rel_dir, "dir", b""))
            for name in filenames:
                p = cur / name
                rel = p.relative_to(root).as_posix()
                if p.is_symlink():
                    entries.append((rel, "link", os.readlink(p).encode("utf-8")))
                else:
                    entries.append((rel, "file", p.read_bytes()))
            for name in dirnames:
                p = cur / name
                if p.is_symlink():
                    rel = p.relative_to(root).as_posix()
                    entries.append((rel, "link", os.readlink(p).encode("utf-8")))
        return sorted(entries)

    def test_r4_dry_run_names_all_move_steps_and_writes_nothing_then_omits_after_move(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        helper = TestR4NetworkHelperEnablementMove()
        pre_tb, _pre_id, p4_tb, _p4_id = helper._build_pre_p4_and_p4_tarballs(s2, tmp_path)
        p4_v2_tb, _p4_v2_id = s2._build_stage2_tarball(
            tmp_path / "tb-p4-v2",
            version="0.15.0",
            commit="c" * 40,
        )

        # 1. Start on a pre-P4 station with no station-id, no marker, and a legacy helper link.
        rc_pre, out_pre = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(pre_tb)]
        )
        assert rc_pre == 0, out_pre
        sid_path = root / "etc" / "silvasonic" / "station-id"
        if sid_path.exists():
            sid_path.unlink()
        marker_path = root / "etc" / "silvasonic" / "network-helper.enabled"
        if marker_path.exists():
            marker_path.unlink()
        wants_dir = root / "etc" / "systemd" / "system" / "silvasonic.target.wants"
        wants_dir.mkdir(parents=True, exist_ok=True)
        legacy_link = wants_dir / "silvasonic-network-helper.service"
        legacy_link.symlink_to("/etc/systemd/system/silvasonic-network-helper.service")

        before_dry = self._snapshot_tree(root)

        # 2. Dry-run upgrade to P4 names all three move steps and writes nothing.
        rc_dry, out_dry = s2._run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(p4_tb)]
        )
        assert rc_dry == 0, out_dry
        assert out_dry["dry_run"] is True
        actions_dry: list[str] = out_dry["actions"]
        assert any("write station-id" in a and "station-id" in a for a in actions_dry), actions_dry
        assert any("write" in a and "network-helper.enabled" in a for a in actions_dry), actions_dry
        assert any(
            "remove legacy enablement link" in a and "silvasonic-network-helper.service" in a
            for a in actions_dry
        ), actions_dry
        assert self._snapshot_tree(root) == before_dry

        # 3. Real install executes the move.
        rc_real, out_real = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc_real == 0, out_real
        assert sid_path.is_file()
        assert marker_path.is_file()
        assert not legacy_link.is_symlink()

        # 4. On a station that has already moved, dry-run names NONE of the three move steps
        #    (both for a subsequent P4 upgrade and for re-running the current P4 release).
        after_move = self._snapshot_tree(root)
        for tb in (p4_v2_tb, p4_tb):
            rc_post, out_post = s2._run_installer(
                bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(tb)]
            )
            assert rc_post == 0, out_post
            post_actions: list[str] = out_post["actions"]
            assert not any("write station-id" in a for a in post_actions), post_actions
            assert not any("network-helper.enabled" in a for a in post_actions), post_actions
            assert not any("remove legacy enablement link" in a for a in post_actions), post_actions
            assert self._snapshot_tree(root) == after_move

    def test_r4_dry_run_convergence_names_legacy_link_removal_when_link_remains(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, _data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        helper = TestR4NetworkHelperEnablementMove()
        _pre_tb, _pre_id, p4_tb, _p4_id = helper._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        wants_dir = root / "etc" / "systemd" / "system" / "silvasonic.target.wants"
        wants_dir.mkdir(parents=True, exist_ok=True)
        legacy_link = wants_dir / "silvasonic-network-helper.service"
        legacy_link.symlink_to("/etc/systemd/system/silvasonic-network-helper.service")

        # Install with --no-start-target writes station-id & marker, leaves legacy link in place.
        rc_ns, out_ns = s2._run_installer(
            bin_dir,
            ["--root", str(root), "install", "--skip-models", "--no-start-target", str(p4_tb)],
        )
        assert rc_ns == 0, out_ns
        assert legacy_link.is_symlink()

        before_dry = self._snapshot_tree(root)
        rc_dry, out_dry = s2._run_installer(
            bin_dir, ["--root", str(root), "--dry-run", "install", "--skip-models", str(p4_tb)]
        )
        assert rc_dry == 0, out_dry
        actions_dry: list[str] = out_dry["actions"]
        assert any(
            "remove legacy enablement link" in a and "silvasonic-network-helper.service" in a
            for a in actions_dry
        ), actions_dry
        assert not any("write station-id" in a for a in actions_dry), actions_dry
        assert not any("network-helper.enabled" in a for a in actions_dry), actions_dry
        assert self._snapshot_tree(root) == before_dry


# ---------------------------------------------------------------------------
# abp4b R5 (L5): ADR-0042 §2.10 and deploy/native/README.md stay aligned
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bR5Docs:
    """abp4b R5 (L5): ADR-0042 §2.10 helper activation and native README command descriptions."""

    def test_r5_adr_0042_section_2_10_uses_marker_file_not_wanted_by(self) -> None:
        adr = (_ROOT / "docs" / "adr" / "0042-native-units-rust-first.md").read_text(
            encoding="utf-8"
        )
        sec = adr.split("### 2.10 Unit Layout Table", 1)[1].split(
            "**4 GB Pi 5 steady-state memory sum", 1
        )[0]
        helper_rows = [
            line
            for line in sec.splitlines()
            if line.startswith("| **`silvasonic-network-helper.service`**")
        ]
        assert len(helper_rows) == 1, helper_rows
        row = helper_rows[0]
        assert "WantedBy=silvasonic.target" not in row, row
        assert "/etc/silvasonic/network-helper.enabled" in row, row
        assert "marker" in row.lower(), row

    def test_r5_native_readme_describes_r1_to_r4(self) -> None:
        readme = (_NATIVE_DIR / "README.md").read_text(encoding="utf-8")

        def _command_row(cmd_prefix: str) -> str:
            rows = [
                line
                for line in readme.splitlines()
                if line.startswith(f"| `install.py {cmd_prefix}")
            ]
            assert len(rows) == 1, f"expected one README row for {cmd_prefix!r}, got {rows!r}"
            return rows[0]

        # R1: set-fleet row documents SILVASONIC_FLEET_REPORT_INTERVAL_S preservation & refusal.
        fleet_row = _command_row("set-fleet")
        assert "SILVASONIC_FLEET_REPORT_INTERVAL_S" in fleet_row
        assert "not mounted" in fleet_row.lower()

        # R2: all four identity command rows document --identity-dir missing parent refusal.
        for cmd in ("init-identity", "set-gateway-login", "set-fleet", "set-network-helper"):
            row = _command_row(cmd)
            assert "--identity-dir" in row and "not mounted" in row.lower(), (cmd, row)

        # R3 & F4: init-identity row covers mismatch & remedy; accept_station lists #10.
        init_row = _command_row("init-identity")
        assert "settings.station.id" in init_row
        assert "disagree" in init_row.lower() and "fleet" in init_row.lower()
        station_id_check_lines = [
            line for line in readme.splitlines() if line.startswith("10. `station_id`:")
        ]
        assert len(station_id_check_lines) == 1, station_id_check_lines
        assert "settings.station.id" in station_id_check_lines[0]

        # R4 & F3: install row documents --dry-run move actions and preflight DB mismatch policy.
        install_row = _command_row("install <tarball>")
        assert "--dry-run" in install_row
        assert "station-id" in install_row and "network-helper.enabled" in install_row
        assert "legacy enablement link" in install_row.lower()
        assert "unreadable or damaged database" in install_row.lower()


# ---------------------------------------------------------------------------
# Review-1 F2: O(1)-memory read of settings.station.id with non-empty WAL
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bF2BoundedMemoryStationIdRead:
    """Review-1 F2: reading station_id from a large WAL DB must not load the DB into RAM."""

    @staticmethod
    def _build_large_wal_db(
        staging: Path, target_dir: Path, station_id: str, *, bulk_mib: int = 100
    ) -> Path:
        staging.mkdir(parents=True, exist_ok=True)
        src_db = staging / "silvasonic.db"
        con = sqlite3.connect(src_db)
        con.execute("PRAGMA page_size = 4096")
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("CREATE TABLE bulk (id INTEGER PRIMARY KEY, pad BLOB)")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.executemany(
            "INSERT INTO bulk(pad) VALUES (zeroblob(?))",
            [(1024 * 1024,) for _ in range(bulk_mib)],
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA wal_autocheckpoint = 0")

        reader = sqlite3.connect(src_db)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM settings").fetchall()

        con.execute(
            "INSERT INTO settings(section, value) VALUES (?, ?)",
            ("station", json.dumps({"id": station_id, "name": "Large WAL Station"})),
        )
        con.commit()

        src_wal = staging / "silvasonic.db-wal"
        assert src_db.stat().st_size >= bulk_mib * 1024 * 1024
        assert src_wal.is_file() and src_wal.stat().st_size > 0

        target_dir.mkdir(parents=True, exist_ok=True)
        dst_db = target_dir / "silvasonic.db"
        dst_wal = target_dir / "silvasonic.db-wal"
        os.link(src_db, dst_db)
        os.link(src_wal, dst_wal)
        reader.close()
        con.close()
        assert sorted(p.name for p in target_dir.iterdir()) == [
            "silvasonic.db",
            "silvasonic.db-wal",
        ]
        return dst_db

    @staticmethod
    def _measure_child_rss_kib(
        code: str, argv: list[str], *, stdin_text: str = ""
    ) -> tuple[int, str, str, int]:
        wrapper = (
            "import json, resource, subprocess, sys\n"
            "payload = json.loads(sys.stdin.read())\n"
            "proc = subprocess.run(\n"
            "    [sys.executable, '-I', '-B', '-c', payload['code'], *payload['argv']],\n"
            "    input=payload['stdin'], capture_output=True, text=True, check=False,\n"
            ")\n"
            "rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
            "print(json.dumps({\n"
            "    'rc': proc.returncode,\n"
            "    'stdout': proc.stdout,\n"
            "    'stderr': proc.stderr,\n"
            "    'rss_kib': rss,\n"
            "}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", wrapper],
            input=json.dumps({"code": code, "argv": argv, "stdin": stdin_text}),
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout)
        return int(res["rc"]), str(res["stdout"]), str(res["stderr"]), int(res["rss_kib"])

    def test_f2_large_wal_db_peak_rss_stays_far_below_db_size(self, tmp_path: Path) -> None:
        expected_id = "01949999-aaaa-7bbb-8ccc-1234567890ab"
        db_dir = tmp_path / "db"
        db_path = self._build_large_wal_db(tmp_path / "stage", db_dir, expected_id, bulk_mib=100)
        limit_kib = 96 * 1024  # Strictly below the 100 MiB DB file size.

        inst = _load_install()
        rc_i, out_i, err_i, rss_i = self._measure_child_rss_kib(
            inst._READ_DB_STATION_ID_HELPER, [str(db_path)]
        )
        assert rc_i == 0, err_i
        assert json.loads(out_i) == {"status": "found", "station_id": expected_id}
        assert rss_i < limit_kib, (
            f"install.py helper peak RSS {rss_i / 1024:.1f} MiB exceeded 96 MiB on 100 MiB DB"
        )
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]

        accept_spec = importlib.util.spec_from_file_location(
            "silvasonic_accept_f2_test", _NATIVE_DIR / "accept_station.py"
        )
        assert accept_spec is not None and accept_spec.loader is not None
        accept_mod = importlib.util.module_from_spec(accept_spec)
        sys.modules[accept_spec.name] = accept_mod
        accept_spec.loader.exec_module(accept_mod)

        # (a) accept_station.py child helper (runuser path)
        rc_a, out_a, err_a, rss_a = self._measure_child_rss_kib(
            accept_mod._SQLITE_STATION_ID_NO_SHM_HELPER,
            [],
            stdin_text=json.dumps({"db_path": str(db_path)}),
        )
        assert rc_a == 0, err_a
        assert json.loads(out_a) == {"status": "found", "station_id": expected_id}
        assert rss_a < limit_kib, (
            f"accept_station helper peak RSS {rss_a / 1024:.1f} MiB exceeded 96 MiB on 100 MiB DB"
        )

        # (b) accept_station.py direct in-process path (same-UID path)
        inproc_code = (
            "import importlib.util, json, pathlib, sys\n"
            "spec = importlib.util.spec_from_file_location('acc', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules[spec.name] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "sid, _, err = mod._read_sqlite_station_id_ro(pathlib.Path(sys.argv[2]))\n"
            "print(json.dumps({'sid': sid, 'err': err}))\n"
        )
        rc_p, out_p, err_p, rss_p = self._measure_child_rss_kib(
            inproc_code, [str(_NATIVE_DIR / "accept_station.py"), str(db_path)]
        )
        assert rc_p == 0, err_p
        assert json.loads(out_p) == {"sid": expected_id, "err": None}
        assert rss_p < limit_kib, (
            f"accept_station.py in-process peak RSS {rss_p / 1024:.1f} MiB exceeded 96 MiB"
        )
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]

    def test_f2_wal_reader_handles_overflow_pages_multipage_btree_and_uncommitted_frames(
        self, tmp_path: Path
    ) -> None:
        """B-tree WAL overlay handles overflow pages, interior pages, updates, and rollbacks."""
        old_id = "01941111-1111-7111-8111-111111111111"
        committed_id = "01942222-2222-7222-8222-222222222222"
        uncommitted_id = "01943333-3333-7333-8333-333333333333"
        stage = tmp_path / "stage-btree"
        stage.mkdir()
        src_db = stage / "silvasonic.db"

        con = sqlite3.connect(src_db)
        con.execute("PRAGMA page_size = 4096")
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Enough rows to force interior B-tree pages (0x05) + multiple leaf pages (0x0d).
        for idx in range(40):
            con.execute(
                "INSERT INTO settings(section, value) VALUES (?, ?)",
                (f"sec_{idx:03d}", json.dumps({"pad": "x" * 600, "idx": idx})),
            )
        con.execute(
            "INSERT INTO settings(section, value) VALUES ('station', ?)",
            (json.dumps({"id": old_id, "pad": "y" * 10000}),),
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA wal_autocheckpoint = 0")

        reader = sqlite3.connect(src_db)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM settings").fetchall()

        # Update station with a >10 KiB payload (overflow pages) in committed WAL frames.
        con.execute(
            "UPDATE settings SET value = ? WHERE section = 'station'",
            (json.dumps({"id": committed_id, "notes": "z" * 12000}),),
        )
        con.commit()

        # Start an uncommitted transaction in WAL so trailing uncommitted frames exist.
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "UPDATE settings SET value = ? WHERE section = 'station'",
            (json.dumps({"id": uncommitted_id, "notes": "w" * 12000}),),
        )
        # Flush uncommitted frames without committing (or keep open while copying).
        db_dir = tmp_path / "db-btree"
        db_dir.mkdir()
        dst_db = db_dir / "silvasonic.db"
        dst_wal = db_dir / "silvasonic.db-wal"
        dst_db.write_bytes(src_db.read_bytes())
        dst_wal.write_bytes((stage / "silvasonic.db-wal").read_bytes())
        con.rollback()
        reader.close()
        con.close()

        inst = _load_install()
        assert inst._read_db_station_id(dst_db) == committed_id
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]

        accept_spec = importlib.util.spec_from_file_location(
            "silvasonic_accept_f2_btree", _NATIVE_DIR / "accept_station.py"
        )
        assert accept_spec is not None and accept_spec.loader is not None
        accept_mod = importlib.util.module_from_spec(accept_spec)
        sys.modules[accept_spec.name] = accept_mod
        accept_spec.loader.exec_module(accept_mod)
        sid, _, err = accept_mod._read_sqlite_station_id_ro(dst_db)
        assert err is None
        assert sid == committed_id
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db", "silvasonic.db-wal"]


# ---------------------------------------------------------------------------
# Review-1 F3 & F4: install on damaged vs mismatching DB + mismatch remedy
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAbp4bF3F4InstallPreflightAndRemedy:
    """Review-1 F3 & F4: install allows damaged DB with valid station-id; mismatch names remedy."""

    def test_f3_install_current_release_allows_damaged_db_and_refuses_mismatch_with_remedy(
        self, tmp_path: Path
    ) -> None:
        s2 = _load_stage2_helpers()
        root, data_dir = s2._setup_station_root(tmp_path)
        bin_dir, _log_file, _state_file = s2._install_fake_tools(tmp_path, root=root)
        helper = TestR4NetworkHelperEnablementMove()
        _pre_tb, _pre_id, p4_tb, _p4_id = helper._build_pre_p4_and_p4_tarballs(s2, tmp_path)

        # 1. Install P4 so current release and valid station-id exist.
        rc1, out1 = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc1 == 0, out1
        sid_path = root / "etc" / "silvasonic" / "station-id"
        file_id = sid_path.read_text(encoding="utf-8").strip()
        db_path = data_dir / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        # (a1) Unreadable / non-SQLite database with valid station-id -> install still succeeds
        #      and emits a warning naming the database and noting identifiers were not compared.
        db_path.write_bytes(b"definitely not a sqlite database\n")
        rc_corrupt, out_corrupt = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc_corrupt == 0, out_corrupt
        corrupt_warnings = out_corrupt.get("warnings", [])
        assert any(str(db_path) in w and "not compared" in w.lower() for w in corrupt_warnings), (
            out_corrupt
        )

        # (a2) Non-UUID settings.station.id with valid station-id -> install still succeeds
        #      and emits a warning naming the database and noting identifiers were not compared.
        db_path.unlink()
        _seed_station_db(db_path, "not-a-valid-uuid")
        rc_bad_uuid, out_bad_uuid = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc_bad_uuid == 0, out_bad_uuid
        bad_uuid_warnings = out_bad_uuid.get("warnings", [])
        assert any(str(db_path) in w and "not compared" in w.lower() for w in bad_uuid_warnings), (
            out_bad_uuid
        )

        # (b) Real UUID mismatch -> install refuses in preflight (exit 3) naming both IDs & remedy.
        other_id = (
            "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
            if file_id != "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
            else "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        )
        db_path.unlink()
        _seed_station_db(db_path, other_id)
        rc_mis, out_mis = s2._run_installer(
            bin_dir, ["--root", str(root), "install", "--skip-models", str(p4_tb)]
        )
        assert rc_mis == 3, out_mis
        err = out_mis.get("error", "")
        assert file_id in err and other_id in err, out_mis
        err_lower = err.lower()
        assert "fleet" in err_lower and "database" in err_lower, out_mis
        assert "medium" in err_lower or "replace" in err_lower, out_mis

    def test_f4_init_identity_mismatch_message_names_fleet_source_and_remedy(
        self, tmp_path: Path
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        id_db = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
        root = tmp_path / "root-f4"
        sid_path = root / "etc" / "silvasonic" / "station-id"
        sid_path.parent.mkdir(parents=True)
        sid_path.write_text(f"{id_file}\n", encoding="utf-8")
        _seed_station_db(root / "var" / "lib" / "silvasonic" / "database" / "silvasonic.db", id_db)

        rc, doc, _, _ = _run_cli(["--root", str(root), "init-identity"])
        assert rc == 3, doc
        err = doc.get("error", "")
        assert id_file in err and id_db in err, doc
        err_lower = err.lower()
        assert "fleet" in err_lower and "database" in err_lower, doc
        assert "medium" in err_lower and str(sid_path) in err, doc
