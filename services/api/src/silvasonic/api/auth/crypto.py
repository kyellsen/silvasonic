"""Cryptographic primitives and password policy for Station API auth (ADR-0034).

Only standard, vetted primitives are permitted here (enforced by
``services/api/tests/unit/test_crypto_guard.py``):

*   ``argon2-cffi`` (Argon2id) for password hashing and verification.
*   ``secrets.token_bytes`` for session, API token and device secrets.
*   ``hashlib.sha256`` for hashing high-entropy tokens and throttle keys.
*   ``hmac.compare_digest`` for constant-time comparison.

Argon2id runs in a worker thread behind a concurrency limit of 1 (B1-F5):
*   It never blocks the FastAPI event loop (SSE streams and media stay responsive).
*   Peak transient Argon2 RAM is strictly capped at one 64 MiB hash under the
    API container's 256 MiB memory limit (``compose.yml``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import secrets
import threading
import unicodedata
import weakref
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import cache

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas.api import ProblemFieldError

#: Minimum password length (ADR-0034 §2; no arbitrary composition rules).
PASSWORD_MIN_LENGTH = 12

#: Maximum password length (``Password`` schema in ``docs/api/openapi.yaml``).
PASSWORD_MAX_LENGTH = 256

#: Lossless raw pre-NFKC length ceiling (4 * PASSWORD_MAX_LENGTH = 1,024 code points).
#: No Unicode scalar value normalizes to empty string under NFKC and canonical
#: composition shrinks at most 4:1, so any raw string above this bound is
#: guaranteed to exceed ``PASSWORD_MAX_LENGTH`` after NFKC.
PASSWORD_RAW_MAX_LENGTH = PASSWORD_MAX_LENGTH * 4

#: Prefix of every station API token (ADR-0034 §2).
API_TOKEN_PREFIX = "sst_"

#: Explicit RFC 9106 low-memory Argon2id parameters (matching ``argon2-cffi`` 25.1 defaults).
#: Pinned explicitly so a future library bump cannot push peak memory past the
#: API container's 256 MiB limit.
ARGON2_TIME_COST = 3
ARGON2_MEMORY_COST_KIB = 65_536  # 64 MiB
ARGON2_PARALLELISM = 4
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

#: Process-wide lock guaranteeing at most one 64 MiB Argon2id computation at a time.
_ARGON2_THREAD_LOCK = threading.Lock()

#: Per-event-loop semaphore of 1 so waiting coroutines suspend without occupying threads.
_LOOP_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)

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
    """Single Argon2id PasswordHasher with pinned RFC 9106 low-memory parameters."""
    return PasswordHasher(
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST_KIB,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        salt_len=ARGON2_SALT_LEN,
        type=Type.ID,
    )


@cache
def _dummy_hash() -> str:
    """Precomputed Argon2id hash used to equalize timing on unknown usernames."""
    return _hasher().hash("silvasonic-dummy-timing-equalizer-value")


def _loop_semaphore() -> asyncio.Semaphore:
    """Return the per-event-loop Argon2id concurrency semaphore (capacity 1)."""
    loop = asyncio.get_running_loop()
    semaphore = _LOOP_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(1)
        _LOOP_SEMAPHORES[loop] = semaphore
    return semaphore


@cache
def _argon2_executor() -> ThreadPoolExecutor:
    """Dedicated single-thread executor so Argon2id never occupies the default pool."""
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="silvasonic-argon2")


async def _run_argon2[T](func: Callable[..., T], *args: object) -> T:
    """Run one Argon2id operation on the dedicated single-thread executor behind a semaphore of 1.

    A caller cancelled while waiting on the semaphore exits before submitting any
    work.  A caller cancelled after submission keeps the semaphore held until the
    in-flight worker thread finishes, then propagates ``CancelledError``.
    """
    loop = asyncio.get_running_loop()
    async with _loop_semaphore():
        fut: asyncio.Future[T] = loop.run_in_executor(_argon2_executor(), func, *args)
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            while not fut.done():
                try:
                    await asyncio.shield(fut)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if fut.done() and not fut.cancelled():
                with contextlib.suppress(BaseException):
                    fut.result()
            raise


def normalize_password(password: str) -> str:
    """Normalize *password* with Unicode NFKC before length, policy, hashing or verification."""
    return unicodedata.normalize("NFKC", password)


def _normalize_if_within_limit(password: str) -> str | None:
    """Normalize *password* to NFKC, returning ``None`` if it exceeds ``PASSWORD_MAX_LENGTH``.

    Rejects inputs longer than :data:`PASSWORD_RAW_MAX_LENGTH` in O(1) before
    calling ``unicodedata.normalize`` so oversized inputs cannot stall the
    event loop or amplify memory under NFKC expansion.
    """
    if len(password) > PASSWORD_RAW_MAX_LENGTH:
        return None
    normalized = normalize_password(password)
    if len(normalized) > PASSWORD_MAX_LENGTH:
        return None
    return normalized


def hash_password_sync(password: str) -> str:
    """Hash *password* with Argon2id synchronously (for CLI tools without an event loop)."""
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_LENGTH} characters long.")
    with _ARGON2_THREAD_LOCK:
        return _hasher().hash(normalized)


def verify_password_sync(password_hash: str, password: str) -> bool:
    """Verify *password* against an Argon2id *password_hash* synchronously."""
    if not password_hash.startswith("$argon2id$"):
        return False
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        return False
    with _ARGON2_THREAD_LOCK:
        try:
            return bool(_hasher().verify(password_hash, normalized))
        except VerifyMismatchError, InvalidHashError, VerificationError:
            return False


def _verify_dummy_password_sync(password: str) -> None:
    """Compute the dummy hash lazily and run one verification inside the worker thread."""
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        return
    with (
        _ARGON2_THREAD_LOCK,
        contextlib.suppress(VerifyMismatchError, InvalidHashError, VerificationError),
    ):
        dummy = _dummy_hash()
        _hasher().verify(dummy, normalized)


async def hash_password(password: str) -> str:
    """Hash *password* with Argon2id off the event loop behind a semaphore of 1."""
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_LENGTH} characters long.")
    return await _run_argon2(hash_password_sync, normalized)


async def verify_password(password_hash: str, password: str) -> bool:
    """Verify *password* against an Argon2id *password_hash* off the event loop."""
    if not password_hash.startswith("$argon2id$"):
        return False
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        return False
    return await _run_argon2(verify_password_sync, password_hash, normalized)


async def verify_dummy_password(password: str) -> None:
    """Run one off-loop Argon2id verification against a dummy hash for timing parity."""
    normalized = _normalize_if_within_limit(password)
    if normalized is None:
        return
    await _run_argon2(_verify_dummy_password_sync, normalized)


def needs_rehash(password_hash: str) -> bool:
    """Return ``True`` if *password_hash* should be rehashed with current parameters."""
    if not password_hash.startswith("$argon2id$"):
        return True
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

    At least 12 characters, at most 256 characters (counted after Unicode NFKC
    normalization), no composition rules, common/leaked passwords and trivial
    single-character repetitions refused.
    """
    canonical = _normalize_if_within_limit(password)
    if canonical is None:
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
    if len(canonical) < PASSWORD_MIN_LENGTH:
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
    normalized = canonical.strip().lower()
    if normalized in COMMON_PASSWORDS or len(set(normalized)) <= 1:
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
    if username:
        stripped_username = username.strip()
        if (
            stripped_username
            and len(stripped_username) <= PASSWORD_RAW_MAX_LENGTH
            and normalized == normalize_password(stripped_username).strip().lower()
        ):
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
