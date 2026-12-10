"""Unit tests for silvasonic.core.crypto — Fernet encryption helpers.

Covers encrypt/decrypt roundtrip, plaintext fallback, wrong key handling,
missing env var, and key generation.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet, InvalidToken
from silvasonic.core.crypto import (
    decrypt_value,
    encrypt_value,
    generate_key,
    load_encryption_key,
)


@pytest.mark.unit
class TestCrypto:
    """Tests for the crypto module."""

    def test_encrypt_decrypt_roundtrip(self) -> None:
        """decrypt_value(encrypt_value(s, k), k) == s."""
        key = Fernet.generate_key()
        plaintext = "my-secret-password-123"

        encrypted = encrypt_value(plaintext, key)
        assert encrypted.startswith("enc:")
        assert encrypted != plaintext

        decrypted = decrypt_value(encrypted, key)
        assert decrypted == plaintext

    def test_plaintext_fallback(self) -> None:
        """No enc: prefix → returned as-is."""
        key = Fernet.generate_key()
        plain = "already-plain-value"

        result = decrypt_value(plain, key)
        assert result == plain

    def test_decrypt_wrong_key_fails(self) -> None:
        """Wrong key → InvalidToken raised."""
        key1 = Fernet.generate_key()
        key2 = Fernet.generate_key()

        encrypted = encrypt_value("secret", key1)

        with pytest.raises(InvalidToken):
            decrypt_value(encrypted, key2)

    def test_load_encryption_key_missing(self) -> None:
        """Env var not set → clear error message."""
        with (
            patch.dict("os.environ", {}, clear=True),
            pytest.raises(RuntimeError, match="SILVASONIC_ENCRYPTION_KEY"),
        ):
            load_encryption_key()

    def test_generate_key_valid_fernet(self) -> None:
        """Generated key is valid Fernet key."""
        key_str = generate_key()
        # Should not raise — valid Fernet key
        f = Fernet(key_str.encode("utf-8"))
        # Verify it can encrypt/decrypt
        token = f.encrypt(b"test")
        assert f.decrypt(token) == b"test"


# Written by an earlier release (cryptography 47.0.0) with a key made for
# this test only.  Credentials in a station's settings stay encrypted across
# updates, so every later release must read them.
_EARLIER_KEY = b"K82ZQ4TK8tSTLtevpamFDbssUI5bb7q9GgjP3IaFDIc="
_EARLIER_VALUE = (
    "enc:gAAAAABrFG2rHdpjom5RwcS-DM92r_bX58GK_G4palg9Yop1HASAi0bmx-0k6SSun4I-7O-r7IPp05a9qm3D"
    "nCLIwIZWsP53Nr-uMM_Zc6T3eO0ACfJtPPNq393DOP5d4GL5rakfPbCC"
)


@pytest.mark.unit
class TestValuesOfEarlierReleases:
    """Values encrypted by an earlier release decrypt unchanged."""

    def test_earlier_value_decrypts(self) -> None:
        """A stored token from an earlier release yields its plaintext."""
        assert decrypt_value(_EARLIER_VALUE, _EARLIER_KEY) == "webdav-app-password: Zaunkönig 7/ä"

    def test_earlier_value_needs_its_key(self) -> None:
        """The same token refuses another key, as before."""
        with pytest.raises(InvalidToken):
            decrypt_value(_EARLIER_VALUE, Fernet.generate_key())


@pytest.mark.unit
class TestLoadCredentialEncryptionKey:
    """Systemd LoadCredential=encryption-key support (ADR-0042 §2.4, Ruling E-4)."""

    def test_credentials_directory_file_strips_newline_and_takes_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cred_key = generate_key()
        env_key = generate_key()
        (tmp_path / "encryption-key").write_text(f"{cred_key}\n", encoding="utf-8")

        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", env_key)

        loaded = load_encryption_key()
        assert loaded == cred_key.encode("utf-8")
        token = encrypt_value("cloud-pass", loaded)
        assert decrypt_value(token, loaded) == "cloud-pass"
        with pytest.raises(InvalidToken):
            decrypt_value(token, env_key.encode("utf-8"))

    def test_falls_back_to_env_when_credentials_directory_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_key = generate_key()
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", f"  {env_key}\n")

        assert load_encryption_key() == env_key.encode("utf-8")

    def test_falls_back_to_env_when_credential_file_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_key = generate_key()
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", env_key)

        assert load_encryption_key() == env_key.encode("utf-8")

    def test_falls_back_to_env_when_credential_file_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_key = generate_key()
        (tmp_path / "encryption-key").write_text("   \n", encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", env_key)

        assert load_encryption_key() == env_key.encode("utf-8")

    def test_missing_in_both_sources_names_both_sources(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        monkeypatch.delenv("SILVASONIC_ENCRYPTION_KEY", raising=False)

        with pytest.raises(RuntimeError) as exc_info:
            load_encryption_key()
        message = str(exc_info.value)
        assert "CREDENTIALS_DIRECTORY/encryption-key" in message
        assert "SILVASONIC_ENCRYPTION_KEY" in message

    def test_empty_credential_file_and_missing_env_raises_without_leaking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "encryption-key").write_text("\n  \n", encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.delenv("SILVASONIC_ENCRYPTION_KEY", raising=False)

        with pytest.raises(RuntimeError) as exc_info:
            load_encryption_key()
        message = str(exc_info.value)
        assert "CREDENTIALS_DIRECTORY/encryption-key" in message
        assert "SILVASONIC_ENCRYPTION_KEY" in message

    def test_invalid_utf8_credential_raises_without_leaking_contents(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel = "SUPER_SECRET_CREDENTIAL_MARKER"
        (tmp_path / "encryption-key").write_bytes(b"\x80\xff" + sentinel.encode("ascii"))
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.delenv("SILVASONIC_ENCRYPTION_KEY", raising=False)

        with pytest.raises(RuntimeError) as exc_info:
            load_encryption_key()
        message = str(exc_info.value)
        assert "CREDENTIALS_DIRECTORY/encryption-key" in message
        assert sentinel not in message
        assert "\\x80" not in message
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    def test_unreadable_credential_file_raises_runtime_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "encryption-key").write_text(generate_key(), encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
        monkeypatch.delenv("SILVASONIC_ENCRYPTION_KEY", raising=False)

        with (
            patch.object(Path, "read_text", side_effect=PermissionError("permission denied")),
            pytest.raises(RuntimeError, match="CREDENTIALS_DIRECTORY/encryption-key"),
        ):
            load_encryption_key()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory mode 0o000")
    def test_unsearchable_credentials_directory_raises_instead_of_falling_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mode 0o000 CREDENTIALS_DIRECTORY must raise RuntimeError, not fall back (L7)."""
        cred_dir = tmp_path / "creds"
        cred_dir.mkdir()
        (cred_dir / "encryption-key").write_text(generate_key(), encoding="utf-8")
        cred_dir.chmod(0o000)
        try:
            monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
            monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", generate_key())
            with pytest.raises(RuntimeError, match="CREDENTIALS_DIRECTORY/encryption-key"):
                load_encryption_key()
        finally:
            cred_dir.chmod(0o700)

    def test_non_directory_credentials_path_raises_instead_of_falling_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A file at CREDENTIALS_DIRECTORY raises RuntimeError instead of falling back (L7)."""
        not_a_dir = tmp_path / "not-a-dir"
        not_a_dir.write_text("x", encoding="utf-8")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(not_a_dir))
        monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", generate_key())

        with pytest.raises(RuntimeError, match="CREDENTIALS_DIRECTORY/encryption-key"):
            load_encryption_key()
