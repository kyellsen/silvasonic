"""Fernet encryption helpers for cloud storage credentials (v0.6.0).

Sensitive values (user, pass) in the ``settings`` JSONB (section ``sync``) are stored with
an ``enc:`` prefix.  The decryption key is loaded from systemd's
``LoadCredential=encryption-key`` (``<CREDENTIALS_DIRECTORY>/encryption-key``) when present,
falling back to ``SILVASONIC_ENCRYPTION_KEY`` in the environment.

Usage::

    from silvasonic.core.crypto import encrypt_value, decrypt_value, load_encryption_key

    key = load_encryption_key()
    token = encrypt_value("my-password", key)   # "enc:gAAAAAB..."
    plain = decrypt_value(token, key)            # "my-password"
    plain = decrypt_value("already-plain", key)  # "already-plain" (fallback)

Key generation::

    python -m silvasonic.core.crypto generate-key
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import structlog
from cryptography.fernet import Fernet

log = structlog.get_logger()

#: Prefix of a value encrypted at rest; a reader that must never pass such a
#: value on (the Station API) tells it by this.
ENCRYPTED_PREFIX = "enc:"
_ENC_PREFIX = ENCRYPTED_PREFIX
_ENV_VAR = "SILVASONIC_ENCRYPTION_KEY"
_CREDENTIALS_DIR_ENV = "CREDENTIALS_DIRECTORY"
_CREDENTIAL_NAME = "encryption-key"


def encrypt_value(plaintext: str, key: bytes) -> str:
    """Fernet-encrypt *plaintext* and return ``enc:<token>`` string."""
    f = Fernet(key)
    token = f.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"{_ENC_PREFIX}{token}"


def decrypt_value(value: str, key: bytes) -> str:
    """Decrypt if ``enc:`` prefix present, otherwise return as-is (plaintext fallback)."""
    if not value.startswith(_ENC_PREFIX):
        return value
    token = value[len(_ENC_PREFIX) :]
    f = Fernet(key)
    return f.decrypt(token.encode("utf-8")).decode("utf-8")


def load_encryption_key() -> bytes:
    """Load the Fernet encryption key from systemd credentials or the environment.

    Resolution order (ADR-0042 §2.4, Ruling E-4):
        1. ``<CREDENTIALS_DIRECTORY>/encryption-key`` when ``CREDENTIALS_DIRECTORY``
           is set and the file exists (trailing newline and surrounding whitespace
           stripped).
        2. ``SILVASONIC_ENCRYPTION_KEY`` in the environment (E-5 container /
           local development fallback).

    Raises:
        RuntimeError: If the credential file cannot be read or decoded, or if
            neither source provides a non-empty key.  Raw key bytes and
            credential file contents are never included in errors or logs.
    """
    cred_dir = os.environ.get(_CREDENTIALS_DIR_ENV, "").strip()
    if cred_dir:
        cred_file = Path(cred_dir) / _CREDENTIAL_NAME
        try:
            st = cred_file.stat()
        except FileNotFoundError:
            st = None
        except OSError:
            msg = f"Failed to access encryption key at {_CREDENTIALS_DIR_ENV}/{_CREDENTIAL_NAME}."
            raise RuntimeError(msg) from None
        if st is not None and stat.S_ISREG(st.st_mode):
            try:
                raw = cred_file.read_text(encoding="utf-8").strip()
            except OSError, UnicodeDecodeError:
                msg = (
                    f"Failed to read encryption key from {_CREDENTIALS_DIR_ENV}/{_CREDENTIAL_NAME}."
                )
                raise RuntimeError(msg) from None
            if raw:
                return raw.encode("utf-8")

    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        msg = (
            f"Encryption key is not set or empty in "
            f"{_CREDENTIALS_DIR_ENV}/{_CREDENTIAL_NAME} or environment variable {_ENV_VAR}. "
            "Generate one with: python -m silvasonic.core.crypto generate-key"
        )
        raise RuntimeError(msg)
    return raw.encode("utf-8")


def generate_key() -> str:
    """Generate a new Fernet key and return it as a string."""
    return Fernet.generate_key().decode("utf-8")


# ---------------------------------------------------------------------------
# CLI entry point: python -m silvasonic.core.crypto generate-key
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "generate-key":
        print(generate_key())
    else:
        print("Usage: python -m silvasonic.core.crypto generate-key", file=sys.stderr)
        sys.exit(1)
