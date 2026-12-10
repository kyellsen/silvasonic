"""Static cryptographic primitive guard for Station API auth modules (ADR-0034).

Enforces ADR-0034 §2 via an explicit allowlist of permitted attributes on
``hashlib`` (``sha256``), ``hmac`` (``compare_digest``), and ``secrets``
(``token_bytes``, ``choice``), plus a blocklist of weak/unvetted crypto
modules and calls across ``services/api/src/silvasonic/api/auth/``,
``setup_code.py``, and ``recover_admin.py``.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

API_SRC = Path(__file__).resolve().parents[2] / "src" / "silvasonic" / "api"
AUTH_PKG = API_SRC / "auth"

#: Explicit allowlist of permitted attributes on stdlib crypto modules (ADR-0034 §2).
ALLOWED_MODULE_ATTRS: dict[str, frozenset[str]] = {
    "hashlib": frozenset({"sha256"}),
    "hmac": frozenset({"compare_digest"}),
    "secrets": frozenset({"token_bytes", "choice"}),
}

#: Forbidden module imports across Station API auth modules.
FORBIDDEN_IMPORTS = frozenset(
    {
        "bcrypt",
        "crypt",
        "cryptography",
        "passlib",
        "random",
        "Crypto",
        "Cryptodome",
        "md5",
        "sha",
        "nacl",
        "jwt",
        "itsdangerous",
    }
)

#: Forbidden dotted imports (prevents reusing SILVASONIC_ENCRYPTION_KEY in auth).
FORBIDDEN_DOTTED_IMPORTS = frozenset({"silvasonic.core.crypto"})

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


def _auth_modules() -> list[Path]:
    modules = sorted(AUTH_PKG.rglob("*.py"))
    for cli_name in ("setup_code.py", "recover_admin.py"):
        candidate = API_SRC / cli_name
        if candidate.exists():
            modules.append(candidate)
    return modules


def _scan_crypto_violations(source: str, filename: str = "<snippet>") -> list[str]:
    """Return all ADR-0034 §2 crypto guard violations in *source*."""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    # Map local alias -> canonical guarded stdlib module name (hashlib / hmac / secrets).
    tracked_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_IMPORTS or alias.name in FORBIDDEN_DOTTED_IMPORTS:
                    violations.append(f"line {node.lineno}: forbidden import {alias.name!r}")
                if root in ALLOWED_MODULE_ATTRS:
                    local = alias.asname or root
                    tracked_aliases[local] = root
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in FORBIDDEN_IMPORTS or node.module in FORBIDDEN_DOTTED_IMPORTS:
                violations.append(f"line {node.lineno}: forbidden import from {node.module!r}")
            for alias in node.names:
                if root in ALLOWED_MODULE_ATTRS:
                    if alias.name == "*":
                        violations.append(
                            f"line {node.lineno}: wildcard import from {node.module!r} is forbidden"
                        )
                    elif alias.name not in ALLOWED_MODULE_ATTRS[root]:
                        violations.append(
                            f"line {node.lineno}: unallowlisted {root}.{alias.name} import "
                            f"(allowed: {sorted(ALLOWED_MODULE_ATTRS[root])})"
                        )
                if alias.name in FORBIDDEN_CALLS:
                    violations.append(f"line {node.lineno}: forbidden symbol {alias.name!r}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            canonical = tracked_aliases.get(node.value.id)
            if canonical is not None and node.attr not in ALLOWED_MODULE_ATTRS[canonical]:
                violations.append(
                    f"line {node.lineno}: unallowlisted {canonical}.{node.attr} "
                    f"(allowed: {sorted(ALLOWED_MODULE_ATTRS[canonical])})"
                )
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_CALLS:
                violations.append(f"line {node.lineno}: forbidden call .{func.attr}()")
            elif isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                violations.append(f"line {node.lineno}: forbidden call {func.id}()")
            elif (
                isinstance(func, ast.Name)
                and func.id == "getattr"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in tracked_aliases
            ):
                canonical = tracked_aliases[node.args[0].id]
                violations.append(
                    f"line {node.lineno}: dynamic getattr() on guarded module {canonical!r}"
                )

    return violations


@pytest.mark.unit
class TestStaticCryptoGuard:
    """AST guard enforcing ADR-0034 §2's explicit cryptographic primitive allowlist."""

    def test_auth_package_is_discovered(self) -> None:
        """Guard scans the auth modules so an empty glob cannot pass silently."""
        names = {path.name for path in _auth_modules()}
        assert {"crypto.py", "setup.py", "throttle.py", "recover_admin.py"} <= names

    @pytest.mark.parametrize("path", _auth_modules(), ids=lambda p: str(p.relative_to(API_SRC)))
    def test_no_forbidden_crypto_imports_or_calls(self, path: Path) -> None:
        """Auth modules import and call only allowlisted primitives (ADR-0034 §2)."""
        assert path.exists(), f"Missing auth module: {path}"
        violations = _scan_crypto_violations(path.read_text(encoding="utf-8"), filename=str(path))
        assert violations == [], f"{path.name} violates crypto guard:\n" + "\n".join(violations)

    def test_allowlist_accepts_vetted_primitives(self) -> None:
        """All ADR-0034 §2 allowlisted attributes pass cleanly."""
        valid = textwrap.dedent(
            """
            import hashlib
            import hmac
            import secrets
            from hashlib import sha256
            from hmac import compare_digest
            from secrets import choice, token_bytes

            _ = hashlib.sha256(b"x").hexdigest()
            _ = sha256(b"x").hexdigest()
            _ = hmac.compare_digest(b"a", b"b")
            _ = compare_digest(b"a", b"b")
            _ = secrets.token_bytes(32)
            _ = token_bytes(32)
            _ = secrets.choice("abc")
            _ = choice("abc")
            """
        )
        assert _scan_crypto_violations(valid) == []

    @pytest.mark.parametrize(
        "snippet",
        [
            pytest.param("import hmac\nhmac.digest(b'k', b'm', 'sha256')\n", id="hmac-digest"),
            pytest.param("import hmac as h\nh.digest(b'k', b'm', 'sha256')\n", id="hmac-alias"),
            pytest.param("from hmac import digest\ndigest(b'k', b'm', 'sha256')\n", id="from-hmac"),
            pytest.param("import hmac\nhmac.HMAC(b'k', b'm', 'sha256')\n", id="hmac-class"),
            pytest.param("import hashlib\nhashlib.sha512(b'x')\n", id="hashlib-sha512"),
            pytest.param("import hashlib as hl\nhl.blake2b(b'x')\n", id="hashlib-blake2b"),
            pytest.param("from hashlib import sha384\nsha384(b'x')\n", id="from-hashlib-sha384"),
            pytest.param("import secrets\nsecrets.token_hex(32)\n", id="secrets-token-hex"),
            pytest.param("from secrets import token_urlsafe\n", id="from-secrets-urlsafe"),
            pytest.param("from hmac import *\n", id="wildcard-hmac"),
            pytest.param("import hmac\ngetattr(hmac, 'digest')\n", id="dynamic-getattr"),
            pytest.param("from silvasonic.core.crypto import encrypt\n", id="core-crypto-reuse"),
            pytest.param("import cryptography\n", id="cryptography-import"),
        ],
    )
    def test_allowlist_rejects_unvetted_primitives(self, snippet: str) -> None:
        """Any attribute outside the ADR-0034 §2 allowlist fails the guard."""
        assert _scan_crypto_violations(snippet), f"Expected violation for:\n{snippet}"
