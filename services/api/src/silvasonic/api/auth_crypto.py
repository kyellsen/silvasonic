"""Cryptographic primitives and password policy for Station API auth (ADR-0034).

Only standard, vetted primitives are permitted here (enforced by
``services/api/tests/unit/test_crypto_guard.py``):

*   ``argon2-cffi`` (Argon2id) for password hashing and verification.
*   ``secrets.token_bytes`` for session, API token and device secrets.
*   ``hashlib.sha256`` for hashing high-entropy tokens and throttle keys.
*   ``hmac.compare_digest`` for constant-time comparison.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from functools import cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas.api import ProblemFieldError

#: Minimum password length (ADR-0034 §2; no arbitrary composition rules).
PASSWORD_MIN_LENGTH = 12

#: Maximum password length (``Password`` schema in ``docs/api/openapi.yaml``).
PASSWORD_MAX_LENGTH = 256

#: Prefix of every station API token (ADR-0034 §2).
API_TOKEN_PREFIX = "sst_"

#: Curated set of common and leaked passwords (12+ characters, lowercased).
#: Refused regardless of casing or leading/trailing whitespace.
COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "123456789012",
        "1234567890123",
        "12345678901234",
        "123456789012345",
        "1234567890123456",
        "012345678901",
        "0123456789012",
        "111111111111",
        "000000000000",
        "999999999999",
        "password1234",
        "password12345",
        "password123456",
        "passwordpassword",
        "passwort1234",
        "passwort12345",
        "qwertyuiop12",
        "qwertyuiopas",
        "qwertyuiopasdf",
        "qwertzuiopas",
        "asdfghjkl123",
        "asdfghjklzxc",
        "zxcvbnmasdfg",
        "letmein12345",
        "welcome12345",
        "administrator",
        "adminadmin12",
        "admin1234567",
        "admin12345678",
        "changeme1234",
        "changeme12345",
        "silvasonic12",
        "silvasonic123",
        "silvasonic1234",
        "silvasonic2025",
        "silvasonic2026",
        "silvasonic2027",
        "raspberrypi1",
        "raspberrypi12",
        "raspberrypi123",
        "iloveyou1234",
        "trustno11234",
        "correcthorsebatterystaple",
        "supersecret1",
        "supersecret12",
        "mysecretpass",
        "secretpassword",
        "defaultpassword",
        "testpassword",
        "testpassword1",
        "p@ssw0rd1234",
        "p@ssword1234",
        "football1234",
        "baseball1234",
        "dragon123456",
        "master123456",
        "monkey123456",
        "shadow123456",
        "sunshine1234",
        "princess1234",
        "starwars1234",
        "whatever1234",
        "abc123456789",
        "abcdefghijkl",
        "abcdefghijklmnop",
        "1q2w3e4r5t6y",
        "1qaz2wsx3edc",
        "zaq12wsxcde3",
        "!qaz2wsx3edc",
        "qazwsxedcrfv",
    }
)


@cache
def _hasher() -> PasswordHasher:
    """Single Argon2id PasswordHasher with argon2-cffi's recommended defaults."""
    return PasswordHasher(type=Type.ID)


@cache
def _dummy_hash() -> str:
    """Precomputed Argon2id hash used to equalize timing on unknown usernames."""
    return _hasher().hash("silvasonic-dummy-timing-equalizer-value")


def hash_password(password: str) -> str:
    """Hash *password* with Argon2id."""
    return _hasher().hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify *password* against an Argon2id *password_hash*."""
    try:
        return bool(_hasher().verify(password_hash, password))
    except VerifyMismatchError, InvalidHashError, VerificationError:
        return False


def verify_dummy_password(password: str) -> None:
    """Run one Argon2id verification against a dummy hash to prevent user enumeration."""
    verify_password(_dummy_hash(), password)


def needs_rehash(password_hash: str) -> bool:
    """Return ``True`` if *password_hash* should be rehashed with current parameters."""
    try:
        return bool(_hasher().check_needs_rehash(password_hash))
    except InvalidHashError:
        return True


def validate_password_policy(
    password: str,
    *,
    username: str | None = None,
    pointer: str = "/password",
) -> None:
    """Enforce the station password policy (ADR-0034 §2).

    At least 12 characters, at most 256 characters, no composition rules,
    common/leaked passwords and trivial single-character repetitions refused.
    """
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ApiError(
            422,
            "validation_failed",
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long.",
            errors=[
                ProblemFieldError(
                    pointer=pointer,
                    code="password_too_short",
                    detail=f"Must be at least {PASSWORD_MIN_LENGTH} characters.",
                )
            ],
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ApiError(
            422,
            "validation_failed",
            f"Password must be at most {PASSWORD_MAX_LENGTH} characters long.",
            errors=[
                ProblemFieldError(
                    pointer=pointer,
                    code="password_too_long",
                    detail=f"Must be at most {PASSWORD_MAX_LENGTH} characters.",
                )
            ],
        )
    normalized = password.strip().lower()
    if normalized in COMMON_PASSWORDS or len(set(password)) <= 1:
        raise ApiError(
            422,
            "validation_failed",
            "This password is too common or predictable; choose a different one.",
            errors=[
                ProblemFieldError(
                    pointer=pointer,
                    code="password_too_weak",
                    detail="Common or predictable passwords are not allowed.",
                )
            ],
        )
    if username and normalized == username.strip().lower():
        raise ApiError(
            422,
            "validation_failed",
            "Password must not be the same as the username.",
            errors=[
                ProblemFieldError(
                    pointer=pointer,
                    code="password_too_weak",
                    detail="Password must differ from the username.",
                )
            ],
        )


def hash_token(raw_token: str) -> str:
    """Return the lowercase SHA-256 hex digest of a high-entropy token or key."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_session_token() -> tuple[str, str]:
    """Generate a 256-bit random session token and its SHA-256 hex digest."""
    raw = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return raw, hash_token(raw)


def generate_api_token() -> tuple[str, str, str]:
    """Generate an ``sst_`` API token, its display prefix and its SHA-256 hex digest."""
    secret_part = secrets.token_bytes(32).hex()
    raw = f"{API_TOKEN_PREFIX}{secret_part}"
    prefix = raw[:8]
    return raw, prefix, hash_token(raw)


def generate_device_id() -> str:
    """Generate a 256-bit random device identifier for the ``silvasonic_device`` cookie."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def constant_time_equal(a: str, b: str) -> bool:
    """Compare two strings in constant time."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
