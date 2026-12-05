"""Unit tests for silvasonic.core.crypto — Fernet encryption helpers.

Covers encrypt/decrypt roundtrip, plaintext fallback, wrong key handling,
missing env var, and key generation.
"""

from __future__ import annotations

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
