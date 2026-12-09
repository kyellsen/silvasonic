"""Static cryptographic primitive guard and password policy unit tests (ADR-0034).

Enforces ADR-0034 §2:
* No custom cryptographic primitives or weak password hashes (``md5``, ``sha1``,
  ``bcrypt``, ``crypt``, ``pbkdf2_hmac``, ``random``, ``passlib``, ``Crypto`` /
  ``Cryptodome``) in Station API authentication modules.
* Password hashing uses Argon2id (``argon2-cffi``).
* Password policy enforces >= 12 characters, <= 256 characters, no arbitrary
  composition rules, and refuses common/leaked passwords.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from silvasonic.api.auth_crypto import (
    COMMON_PASSWORDS,
    constant_time_equal,
    generate_api_token,
    generate_session_token,
    hash_password,
    hash_token,
    validate_password_policy,
    verify_dummy_password,
    verify_password,
)
from silvasonic.apikit.problems import ApiError

API_SRC = Path(__file__).resolve().parents[2] / "src" / "silvasonic" / "api"

#: Auth modules subject to the strict cryptographic primitive guard.
AUTH_MODULES = (
    API_SRC / "auth_crypto.py",
    API_SRC / "auth.py",
    API_SRC / "auth_throttle.py",
    API_SRC / "audit.py",
    API_SRC / "routes" / "setup.py",
    API_SRC / "routes" / "auth.py",
    API_SRC / "routes" / "users.py",
)

#: Forbidden module imports across Station API auth modules.
FORBIDDEN_IMPORTS = frozenset(
    {
        "bcrypt",
        "crypt",
        "passlib",
        "random",
        "Crypto",
        "Cryptodome",
        "md5",
        "sha",
    }
)

#: Forbidden attribute/function calls across Station API auth modules.
FORBIDDEN_CALLS = frozenset(
    {
        "md5",
        "sha1",
        "pbkdf2_hmac",
        "scrypt",
        "hashpw",
        "gensalt",
        "checkpw",
        "new",  # hashlib.new("md5", ...)
    }
)


@pytest.mark.unit
class TestStaticCryptoGuard:
    """AST guard refusing weak or custom cryptographic primitives in auth modules."""

    @pytest.mark.parametrize("path", AUTH_MODULES, ids=lambda p: p.name)
    def test_no_forbidden_crypto_imports_or_calls(self, path: Path) -> None:
        """Auth modules import and call only vetted primitives (ADR-0034 §2)."""
        assert path.exists(), f"Missing auth module: {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations: list[str] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in FORBIDDEN_IMPORTS:
                        violations.append(f"line {node.lineno}: forbidden import {alias.name!r}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".", 1)[0]
                if root in FORBIDDEN_IMPORTS:
                    violations.append(f"line {node.lineno}: forbidden import from {node.module!r}")
                for alias in node.names:
                    if alias.name in FORBIDDEN_CALLS:
                        violations.append(f"line {node.lineno}: forbidden symbol {alias.name!r}")
            elif isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_CALLS:
                    violations.append(f"line {node.lineno}: forbidden call .{func.attr}()")
                elif isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                    violations.append(f"line {node.lineno}: forbidden call {func.id}()")

        assert violations == [], f"{path.name} violates crypto guard:\n" + "\n".join(violations)

    def test_password_hasher_uses_argon2id(self) -> None:
        """Password hashes produced by auth_crypto are Argon2id ($argon2id$)."""
        hashed = hash_password("correct-battery-phrase-2026")
        assert hashed.startswith("$argon2id$")
        assert verify_password(hashed, "correct-battery-phrase-2026") is True
        assert verify_password(hashed, "wrong-battery-phrase-2026") is False

    def test_verify_password_rejects_non_argon2_hash(self) -> None:
        """Legacy bcrypt or malformed hashes are never accepted as valid."""
        assert verify_password("$2b$12$abcdefghijklmnopqrstuv", "anything123456") is False
        assert verify_password("not-a-hash", "anything123456") is False

    def test_dummy_verification_completes_without_error(self) -> None:
        """Dummy Argon2id check runs cleanly for unknown-user timing equalization."""
        verify_dummy_password("unknown-user-password-attempt")

    def test_token_generators_and_constant_time_equal(self) -> None:
        """Session and API tokens carry high entropy and SHA-256 hex digests."""
        raw_s, hash_s = generate_session_token()
        assert len(raw_s) >= 40
        assert len(hash_s) == 64
        assert hash_token(raw_s) == hash_s

        raw_t, prefix, hash_t = generate_api_token()
        assert raw_t.startswith("sst_")
        assert len(raw_t) == 4 + 64
        assert prefix == raw_t[:8]
        assert hash_token(raw_t) == hash_t

        assert constant_time_equal("abc", "abc") is True
        assert constant_time_equal("abc", "abd") is False


@pytest.mark.unit
class TestPasswordPolicy:
    """Password policy: >= 12 chars, no composition rules, common passwords refused."""

    @pytest.mark.parametrize(
        "password",
        [
            "alllowercasepass",  # no uppercase, digits or symbols required
            "waldkauz im nebel",  # spaces allowed
            "äöüß-bioakustik",  # unicode allowed
            "a" * 11 + "b",  # exactly 12 chars, not all identical
        ],
    )
    def test_valid_passwords_accepted(self, password: str) -> None:
        """Long passwords without arbitrary composition rules pass."""
        validate_password_policy(password)

    def test_short_password_refused(self) -> None:
        """Passwords shorter than 12 characters are refused with 422."""
        with pytest.raises(ApiError) as exc:
            validate_password_policy("short123456")
        assert exc.value.status == 422
        assert exc.value.code == "validation_failed"

    def test_too_long_password_refused(self) -> None:
        """Passwords longer than 256 characters are refused with 422."""
        with pytest.raises(ApiError) as exc:
            validate_password_policy("a" * 250 + "bcdefgh")
        assert exc.value.status == 422

    @pytest.mark.parametrize("weak", sorted(list(COMMON_PASSWORDS)[:8]))
    def test_common_passwords_refused(self, weak: str) -> None:
        """Common and leaked passwords are refused regardless of case."""
        with pytest.raises(ApiError) as exc:
            validate_password_policy(weak.upper())
        assert exc.value.status == 422
        assert exc.value.errors is not None
        assert exc.value.errors[0].code == "password_too_weak"

    def test_repeated_single_char_refused(self) -> None:
        """Trivial single-character repetition is refused."""
        with pytest.raises(ApiError) as exc:
            validate_password_policy("a" * 16)
        assert exc.value.status == 422

    def test_password_matching_username_refused(self) -> None:
        """A password identical to the username is refused."""
        with pytest.raises(ApiError) as exc:
            validate_password_policy("station_operator", username="Station_Operator")
        assert exc.value.status == 422
