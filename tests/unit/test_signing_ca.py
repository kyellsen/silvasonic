"""Unit tests for ``scripts/signing_ca.py`` (ADR-0044 §6 D6, R4)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest


def _x509_text(cert_path: Path) -> str:
    proc = subprocess.run(
        ["openssl", "x509", "-in", str(cert_path), "-noout", "-text"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


@pytest.mark.unit
class TestSigningCaCliAndHierarchy:
    """R4: offline root CA creation, signer issuance, and public-only keyring management."""

    def test_create_root_cli_refuses_without_terminal_and_has_no_unencrypted_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import signing_ca

        root_dir = tmp_path / "root"
        # Ensure non-TTY stdin/stdout triggers refusal.
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)

        rc = signing_ca.main(["create-root", "--out", str(root_dir)])
        assert rc != 0
        assert not root_dir.exists()
        assert "terminal" in capsys.readouterr().err.lower()

        # Confirm the test-only unencrypted path is unreachable from the CLI.
        parser = signing_ca._build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["create-root", "--out", str(root_dir), "--unencrypted"])
        with pytest.raises(SystemExit):
            parser.parse_args(["create-root", "--out", str(root_dir), "--no-passphrase"])
        with pytest.raises(SystemExit):
            parser.parse_args(["create-root", "--out", str(root_dir), "--nodes"])

    def test_create_root_extensions_curve_lifetime_permissions_and_no_overwrite(
        self, tmp_path: Path
    ) -> None:
        import signing_ca

        root_dir = tmp_path / "root"
        info = signing_ca._create_root_for_tests(root_dir)

        key_path = root_dir / "root.key.pem"
        cert_path = root_dir / "root.cert.pem"
        assert key_path.is_file()
        assert cert_path.is_file()
        assert stat.S_IMODE(root_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

        text = _x509_text(cert_path)
        assert "secp384r1" in text or "P-384" in text
        assert "CA:TRUE, pathlen:1" in text
        assert "Certificate Sign" in text
        # 20-year default lifetime (~7300 days).
        span_days = (info.not_after - info.not_before).days
        assert 7299 <= span_days <= 7306

        # Refuses to overwrite an existing root directory.
        with pytest.raises(signing_ca.SigningCAError, match="already exists"):
            signing_ca._create_root_for_tests(root_dir)

    def test_issue_signer_properties_and_root_end_cap(self, tmp_path: Path) -> None:
        import signing_ca

        root_dir = tmp_path / "root"
        signing_ca._create_root_for_tests(root_dir, days=365)

        signer_dir = tmp_path / "signer"
        rc = signing_ca.main(
            [
                "issue-signer",
                "--root",
                str(root_dir),
                "--out",
                str(signer_dir),
                "--days",
                "180",
            ]
        )
        assert rc == 0

        key_path = signer_dir / "signer.key.pem"
        cert_path = signer_dir / "signer.cert.pem"
        assert key_path.is_file()
        assert cert_path.is_file()
        assert stat.S_IMODE(signer_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

        text = _x509_text(cert_path)
        assert "prime256v1" in text or "P-256" in text
        assert "CA:FALSE" in text
        assert "Digital Signature" in text
        assert "Code Signing" in text

        # Root directory must not be mutated (e.g. no .srl file created).
        assert sorted(p.name for p in root_dir.iterdir()) == ["root.cert.pem", "root.key.pem"]

        # Refuses issuing a signer whose end date would exceed the root's end date.
        too_long_dir = tmp_path / "signer-too-long"
        rc_long = signing_ca.main(
            [
                "issue-signer",
                "--root",
                str(root_dir),
                "--out",
                str(too_long_dir),
                "--days",
                "730",
            ]
        )
        assert rc_long != 0
        assert not (too_long_dir / "signer.cert.pem").exists()

        # Refuses to overwrite existing signer directory.
        rc_dup = signing_ca.main(
            [
                "issue-signer",
                "--root",
                str(root_dir),
                "--out",
                str(signer_dir),
                "--days",
                "180",
            ]
        )
        assert rc_dup != 0

    def test_keyring_adds_public_certs_lists_entries_and_refuses_private_keys(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import signing_ca

        root_a = tmp_path / "root-a"
        root_b = tmp_path / "root-b"
        signing_ca._create_root_for_tests(root_a, cn="Silvasonic Test Root A")
        signing_ca._create_root_for_tests(root_b, cn="Silvasonic Test Root B")

        keyring_path = tmp_path / "slot-keyring.pem"
        rc = signing_ca.main(
            [
                "keyring",
                "--add",
                str(root_a / "root.cert.pem"),
                "--add",
                str(root_b / "root.cert.pem"),
                "--out",
                str(keyring_path),
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "Silvasonic Test Root A" in out
        assert "Silvasonic Test Root B" in out
        assert "sha256" in out.lower()

        entries = signing_ca.read_keyring_entries(keyring_path)
        assert len(entries) == 2
        assert "Silvasonic Test Root A" in entries[0].subject
        assert "Silvasonic Test Root B" in entries[1].subject

        # Adding an already-present cert deduplicates cleanly.
        rc_again = signing_ca.main(
            [
                "keyring",
                "--add",
                str(root_a / "root.cert.pem"),
                "--out",
                str(keyring_path),
            ]
        )
        assert rc_again == 0
        assert len(signing_ca.read_keyring_entries(keyring_path)) == 2

        # Refuses a private key file.
        rc_key = signing_ca.main(
            [
                "keyring",
                "--add",
                str(root_a / "root.key.pem"),
                "--out",
                str(tmp_path / "bad-keyring.pem"),
            ]
        )
        assert rc_key != 0
        assert not (tmp_path / "bad-keyring.pem").exists()

        # Refuses a combined file containing both a certificate and a private key.
        combined = tmp_path / "combined.pem"
        combined.write_bytes(
            (root_a / "root.cert.pem").read_bytes() + (root_a / "root.key.pem").read_bytes()
        )
        rc_combined = signing_ca.main(
            [
                "keyring",
                "--add",
                str(combined),
                "--out",
                str(tmp_path / "bad-combined.pem"),
            ]
        )
        assert rc_combined != 0
        assert not (tmp_path / "bad-combined.pem").exists()

    def test_create_root_with_pty_encrypts_private_key_via_openssl_prompt(
        self, tmp_path: Path
    ) -> None:
        """Real CLI create-root via a PTY encrypts the key; passphrase never in argv or output."""
        import pty
        import select
        import sys
        import termios

        root_dir = tmp_path / "encrypted-root"
        master_fd, slave_fd = pty.openpty()
        # Disable PTY echo upfront so a busy machine cannot echo our write before
        # openssl's own termios call toggles ECHO off; any passphrase in `captured`
        # would then come from signing_ca.py or openssl itself.
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        script_path = Path(__file__).resolve().parents[2] / "scripts" / "signing_ca.py"

        # Detach from parent's controlling terminal and attach slave_fd as /dev/tty
        # so OpenSSL's direct /dev/tty passphrase prompt talks to our PTY pair.
        launcher = (
            "import fcntl, os, sys, termios; "
            "os.setsid(); "
            "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
            "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                launcher,
                str(script_path),
                "create-root",
                "--out",
                str(root_dir),
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)

        passphrase = "test-only-ephemeral-passphrase"
        captured = bytearray()
        sent_count = 0
        try:
            while True:
                ready, _, _ = select.select([master_fd], [], [], 1.0)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)
                text = captured.decode("utf-8", errors="replace")
                prompts = text.lower().count("pass phrase:") + text.lower().count("passphrase:")
                while sent_count < prompts:
                    os.write(master_fd, (passphrase + "\n").encode("utf-8"))
                    sent_count += 1
        finally:
            os.close(master_fd)

        rc = proc.wait()
        assert rc == 0, captured.decode("utf-8", errors="replace")
        assert sent_count >= 2, f"expected openssl to prompt twice, got output: {captured!r}"
        assert passphrase.encode("utf-8") not in bytes(captured)

        key_text = (root_dir / "root.key.pem").read_text(encoding="utf-8")
        assert "BEGIN ENCRYPTED PRIVATE KEY" in key_text
        assert stat.S_IMODE(root_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((root_dir / "root.key.pem").stat().st_mode) == 0o600

        # Issuing a signer from an encrypted root without a terminal is refused cleanly.
        signer_dir = tmp_path / "signer-no-tty"
        no_tty = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "issue-signer",
                "--root",
                str(root_dir),
                "--out",
                str(signer_dir),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        assert no_tty.returncode != 0
        assert "terminal" in no_tty.stderr.lower()
        assert not signer_dir.exists()

    def test_issue_signer_from_encrypted_root_via_pty(self, tmp_path: Path) -> None:
        """up2 R15(e): issue-signer from an encrypted root through a PTY succeeds cleanly."""
        import pty
        import re
        import select
        import sys
        import termios

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "signing_ca.py"
        passphrase = "test-only-ephemeral-passphrase"
        prompt_re = re.compile(r"pass\s*phrase[^:\n]*:", re.IGNORECASE)

        def _run_via_pty(cli_args: list[str]) -> tuple[int, bytes, int]:
            master_fd, slave_fd = pty.openpty()
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
            launcher = (
                "import fcntl, os, sys, termios; "
                "os.setsid(); "
                "fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
                "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", launcher, str(script_path), *cli_args],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            captured = bytearray()
            sent = 0
            try:
                while True:
                    ready, _, _ = select.select([master_fd], [], [], 1.0)
                    if not ready:
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    captured.extend(chunk)
                    text = captured.decode("utf-8", errors="replace")
                    prompts = len(prompt_re.findall(text))
                    while sent < prompts:
                        os.write(master_fd, (passphrase + "\n").encode("utf-8"))
                        sent += 1
            finally:
                os.close(master_fd)
            return proc.wait(), bytes(captured), sent

        root_dir = tmp_path / "encrypted-root"
        rc_root, out_root, prompts_root = _run_via_pty(["create-root", "--out", str(root_dir)])
        assert rc_root == 0, out_root.decode("utf-8", errors="replace")
        assert prompts_root >= 2
        assert passphrase.encode("utf-8") not in out_root

        signer_dir = tmp_path / "issued-signer"
        rc_sign, out_sign, prompts_sign = _run_via_pty(
            ["issue-signer", "--root", str(root_dir), "--out", str(signer_dir), "--days", "365"]
        )
        assert rc_sign == 0, out_sign.decode("utf-8", errors="replace")
        assert prompts_sign >= 1, f"expected openssl passphrase prompt, got: {out_sign!r}"
        assert passphrase.encode("utf-8") not in out_sign

        assert (signer_dir / "signer.key.pem").is_file()
        assert (signer_dir / "signer.cert.pem").is_file()
        assert stat.S_IMODE(signer_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((signer_dir / "signer.key.pem").stat().st_mode) == 0o600
        assert sorted(p.name for p in root_dir.iterdir()) == ["root.cert.pem", "root.key.pem"]

        verify_proc = subprocess.run(
            [
                "openssl",
                "verify",
                "-CAfile",
                str(root_dir / "root.cert.pem"),
                str(signer_dir / "signer.cert.pem"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_proc.returncode == 0, verify_proc.stderr
