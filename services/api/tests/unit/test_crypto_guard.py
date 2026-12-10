"""Static cryptographic primitive guard for Station API auth modules (ADR-0034).

Enforces ADR-0034 §2: no custom cryptographic primitives or weak password hashes
(``md5``, ``sha1``, ``bcrypt``, ``crypt``, ``pbkdf2_hmac``, ``random``,
``passlib``, ``Crypto`` / ``Cryptodome``) anywhere in the Station API sign-in
package or its CLI entry points.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

API_SRC = Path(__file__).resolve().parents[2] / "src" / "silvasonic" / "api"
AUTH_PKG = API_SRC / "auth"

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


def _auth_modules() -> list[Path]:
    modules = sorted(AUTH_PKG.rglob("*.py"))
    for cli_name in ("setup_code.py", "recover_admin.py"):
        candidate = API_SRC / cli_name
        if candidate.exists():
            modules.append(candidate)
    return modules


@pytest.mark.unit
class TestStaticCryptoGuard:
    """AST guard refusing weak or custom cryptographic primitives in auth modules."""

    def test_auth_package_is_discovered(self) -> None:
        """Guard scans at least the crypto module so an empty glob cannot pass silently."""
        names = {path.name for path in _auth_modules()}
        assert "crypto.py" in names

    @pytest.mark.parametrize("path", _auth_modules(), ids=lambda p: str(p.relative_to(API_SRC)))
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
