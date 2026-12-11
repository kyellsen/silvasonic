"""Unit tests for setup code generation, file permissions, CLI and no-log guarantee (R2, B1-F1)."""

from __future__ import annotations

import contextlib
import errno
import logging
import math
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import structlog.testing
from silvasonic.api import recover_admin
from silvasonic.api import setup_code as setup_code_cli
from silvasonic.api.auth import tokens as auth_tokens
from silvasonic.api.auth.setup import (
    SETUP_CODE_ALPHABET,
    SETUP_CODE_LENGTH,
    SetupCodeExistsError,
    create_setup_code_file,
    generate_setup_code,
    normalize_setup_code,
)
from silvasonic.api.settings import ApiSettings


@pytest.mark.unit
class TestSetupCodeGenerationAndFile:
    """Setup code entropy, 0600 exclusive file creation, never overwritten, never logged (R2)."""

    def test_generated_code_has_about_100_bits_of_entropy(self) -> None:
        """20 symbols from a 32-char alphabet provide exactly 100 bits of entropy."""
        code = generate_setup_code()
        raw_symbols = normalize_setup_code(code)
        assert len(raw_symbols) == SETUP_CODE_LENGTH
        assert set(raw_symbols) <= set(SETUP_CODE_ALPHABET)
        bits = len(raw_symbols) * math.log2(len(SETUP_CODE_ALPHABET))
        assert bits >= 100.0
        # Two consecutive codes must never collide.
        assert code != generate_setup_code()

    def test_create_setup_code_file_sets_0600_never_overwrites_and_never_logs(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """File is created exclusively with mode 0600, never overwritten, and never logged."""
        target = tmp_path / "auth" / "setup.code"

        with (
            caplog.at_level(logging.DEBUG),
            structlog.testing.capture_logs() as captured,
        ):
            created = create_setup_code_file(target)

        assert target.is_file()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert target.read_text(encoding="utf-8").strip() == created

        # Must never appear in any structlog or stdlib log record (raw or normalized).
        normalized = normalize_setup_code(created)
        for event in captured:
            rendered = repr(event)
            assert created not in rendered
            assert normalized not in rendered
        assert created not in caplog.text
        assert normalized not in caplog.text

        # Second call MUST refuse rather than overwrite.
        with pytest.raises(SetupCodeExistsError):
            create_setup_code_file(target)
        assert target.read_text(encoding="utf-8").strip() == created

    def test_cli_creates_once_from_setting_or_flag_and_never_overwrites(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """CLI entry point reads API_SETUP_CODE_PATH or --path and enforces no-overwrite."""
        target = tmp_path / "setup.code"
        monkeypatch.setenv("SILVASONIC_API_SETUP_CODE_PATH", str(target))
        assert target == ApiSettings().API_SETUP_CODE_PATH

        with structlog.testing.capture_logs() as captured:
            exit_code = setup_code_cli.main([])
        assert exit_code == setup_code_cli.EXIT_OK
        out = capsys.readouterr().out.strip()
        assert out == target.read_text(encoding="utf-8").strip()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        for event in captured:
            assert out not in repr(event)

        # Running again without --if-missing fails with EXIT_EXISTS and keeps content.
        exit_again = setup_code_cli.main(["--path", str(target)])
        assert exit_again == setup_code_cli.EXIT_EXISTS
        assert target.read_text(encoding="utf-8").strip() == out

        # Running with --if-missing succeeds idempotently without overwriting or re-printing secret.
        capsys.readouterr()
        exit_idempotent = setup_code_cli.main(["--path", str(target), "--if-missing"])
        assert exit_idempotent == setup_code_cli.EXIT_OK
        assert out not in capsys.readouterr().out
        assert target.read_text(encoding="utf-8").strip() == out

    def test_cli_subprocess_stdout_contains_only_the_setup_code(self, tmp_path: Path) -> None:
        """Real CLI execution emits only the setup code on stdout, never structlog lines (F1)."""
        target = tmp_path / "subprocess_setup.code"
        proc = subprocess.run(
            [sys.executable, "-m", "silvasonic.api.setup_code", "--path", str(target)],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        assert proc.returncode == setup_code_cli.EXIT_OK, proc.stderr
        stored = target.read_text(encoding="utf-8").strip()
        assert proc.stdout.strip() == stored
        assert "\n" not in proc.stdout.strip()
        assert "auth.setup_code_created" not in proc.stdout
        assert stored not in proc.stderr

    @pytest.mark.parametrize("raw_env", ["", "   "])
    def test_empty_env_var_resolves_to_none_and_exits_usage(
        self, monkeypatch: pytest.MonkeyPatch, raw_env: str
    ) -> None:
        """Empty/blank SILVASONIC_API_SETUP_CODE_PATH must be None, not Path('.') (R2-F1)."""
        monkeypatch.setenv("SILVASONIC_API_SETUP_CODE_PATH", raw_env)
        assert ApiSettings().API_SETUP_CODE_PATH is None
        assert setup_code_cli.main([]) == setup_code_cli.EXIT_USAGE
        assert setup_code_cli.main(["--if-missing"]) == setup_code_cli.EXIT_USAGE

    def test_directory_target_is_rejected_not_treated_as_existing_code(
        self, tmp_path: Path
    ) -> None:
        """Passing a directory path raises IsADirectoryError and never exits 0 on --if-missing."""
        with pytest.raises(IsADirectoryError):
            create_setup_code_file(tmp_path)
        assert (
            setup_code_cli.main(["--path", str(tmp_path), "--if-missing"])
            == setup_code_cli.EXIT_FAILED
        )
        assert setup_code_cli.main(["--path", str(tmp_path)]) == setup_code_cli.EXIT_FAILED

    @pytest.mark.parametrize("bad_arg", ["", "   "])
    def test_empty_cli_path_flag_exits_with_usage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_arg: str
    ) -> None:
        """Empty --path flag fails argparse with EXIT_USAGE instead of resolving to '.'."""
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit) as exc:
            setup_code_cli.main(["--path", bad_arg, "--if-missing"])
        assert exc.value.code == setup_code_cli.EXIT_USAGE

    def test_normalize_setup_code_rejects_overlong_input(self) -> None:
        """normalize_setup_code refuses strings longer than 64 characters (C-3)."""
        assert len(normalize_setup_code("A" * 64)) == 64
        with pytest.raises(ValueError, match="64"):
            normalize_setup_code("A" * 65)

    def test_dangling_and_regular_symlinks_fail_instead_of_exiting_0_on_if_missing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A symlink (dangling or pointing at a file) is never treated as a ready regular file."""
        dangling = tmp_path / "dangling.code"
        dangling.symlink_to(tmp_path / "does-not-exist.code")

        with pytest.raises(OSError) as exc:
            create_setup_code_file(dangling)
        assert not isinstance(exc.value, SetupCodeExistsError)

        capsys.readouterr()
        assert (
            setup_code_cli.main(["--path", str(dangling), "--if-missing"])
            == setup_code_cli.EXIT_FAILED
        )
        assert "symlink" in capsys.readouterr().err.lower()
        assert setup_code_cli.main(["--path", str(dangling)]) == setup_code_cli.EXIT_FAILED

        real_file = tmp_path / "real.code"
        real_file.write_text("ABCD-EFGH-JKLM-NPQR-STUV\n", encoding="utf-8")
        link_to_file = tmp_path / "link.code"
        link_to_file.symlink_to(real_file)

        capsys.readouterr()
        assert (
            setup_code_cli.main(["--path", str(link_to_file), "--if-missing"])
            == setup_code_cli.EXIT_FAILED
        )
        assert "symlink" in capsys.readouterr().err.lower()

    def test_cli_ignores_invalid_unrelated_trusted_proxies_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A typo in SILVASONIC_API_TRUSTED_PROXIES must not break setup_code CLI (L-4)."""
        target = tmp_path / "setup-bad-proxy.code"
        monkeypatch.setenv("SILVASONIC_API_SETUP_CODE_PATH", str(target))
        monkeypatch.setenv("SILVASONIC_API_TRUSTED_PROXIES", "bad")

        with structlog.testing.capture_logs():
            assert setup_code_cli.main([]) == setup_code_cli.EXIT_OK
        out = capsys.readouterr().out.strip()
        assert target.is_file()
        assert out == target.read_text(encoding="utf-8").strip()


@pytest.mark.unit
class TestSecretFileFdCleanup:
    """Failing os.fchmod closes the open descriptor and removes any temp/target file."""

    @pytest.mark.parametrize(
        ("label", "invoke"),
        [
            (
                "create_setup_code_file",
                lambda p: create_setup_code_file(p),
            ),
            (
                "tokens._stage_secret_file",
                lambda p: auth_tokens._stage_secret_file(p, "sst_fake-secret"),
            ),
            (
                "tokens._restore_secret_file",
                lambda p: auth_tokens._restore_secret_file(p, b"old\n", mode=0o600),
            ),
            (
                "recover_admin._stage_setup_code_file",
                lambda p: recover_admin._stage_setup_code_file(p, "ABCD-EFGH"),
            ),
            (
                "recover_admin._restore_setup_code_file",
                lambda p: recover_admin._restore_setup_code_file(
                    p,
                    backup_bytes=b"ABCD-EFGH\n",
                    backup_mode=0o600,
                    backup_symlink=None,
                ),
            ),
        ],
        ids=lambda item: item if isinstance(item, str) else "",
    )
    def test_fchmod_failure_does_not_leak_fd_or_leave_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        label: str,
        invoke: Callable[[Path], object],
    ) -> None:
        """All five secret-file helpers close fd and unlink the path when os.fchmod raises."""
        seen_fds: list[int] = []

        def fail_fchmod(fd: int, _mode: int) -> None:
            seen_fds.append(fd)
            raise PermissionError(errno.EPERM, "simulated fchmod failure")

        monkeypatch.setattr(os, "fchmod", fail_fchmod)
        target = tmp_path / "secret.file"
        try:
            with pytest.raises(PermissionError):
                invoke(target)
            assert len(seen_fds) == 1, f"{label} did not invoke os.fchmod"
            leaked = False
            try:
                os.fstat(seen_fds[0])
                leaked = True
            except OSError as exc:
                assert exc.errno == errno.EBADF
            assert not leaked, f"{label} leaked open file descriptor {seen_fds[0]}"
            assert list(tmp_path.iterdir()) == []
        finally:
            for fd in seen_fds:
                with contextlib.suppress(OSError):
                    os.close(fd)
