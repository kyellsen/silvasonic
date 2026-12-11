"""Unit tests for authorization policy, token scopes (B1-F12) and audit redaction."""

from __future__ import annotations

import uuid

import pytest
from silvasonic.api import auth
from silvasonic.api.auth.audit import sanitize_changes
from silvasonic.api.auth.policy import (
    VALID_TOKEN_SCOPES,
    Principal,
    authorize_principal,
    min_role,
    role_allows,
)
from silvasonic.apikit.problems import ApiError


@pytest.mark.unit
class TestRoleAndScopePolicy:
    """Role ordering, session-only guard, and read-only token scope check (B1-F12)."""

    def test_role_ordering_and_min_role(self) -> None:
        """Role hierarchy is public < viewer < operator < admin; unknown roles never pass."""
        assert role_allows("admin", "admin") is True
        assert role_allows("admin", "viewer") is True
        assert role_allows("operator", "viewer") is True
        assert role_allows("operator", "admin") is False
        assert role_allows("viewer", "operator") is False
        assert role_allows("unknown", "viewer") is False
        assert role_allows("admin", "unknown") is False

        assert min_role("admin", "viewer") == "viewer"
        assert min_role("operator", "admin") == "operator"
        assert min_role("viewer", "viewer") == "viewer"

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_read_only_personal_token_allows_safe_methods(self, method: str) -> None:
        """A read-only token with admin role may call safe methods up to admin (B1-F12)."""
        principal = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="alice",
            token_id=uuid.UUID(int=2),
            token_name="audit-reader",
            scopes=("read",),
        )
        assert authorize_principal(principal, "admin", method=method) is principal
        assert authorize_principal(principal, "viewer", method=method) is principal

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_read_only_personal_token_refuses_unsafe_methods(self, method: str) -> None:
        """A read-only admin token is refused on every unsafe method (B1-F12)."""
        principal = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="alice",
            token_id=uuid.UUID(int=2),
            token_name="audit-reader",
            scopes=("read",),
        )
        with pytest.raises(ApiError) as exc:
            authorize_principal(principal, "viewer", method=method)
        assert exc.value.status == 403
        assert exc.value.code == "forbidden"

    def test_full_role_personal_token_allows_writes_up_to_role_but_not_session_only(self) -> None:
        """A token with scopes=None carries its full role except session-only actions."""
        principal = Principal(
            kind="token",
            role="operator",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="bob",
            token_id=uuid.UUID(int=3),
            token_name="automation",
            scopes=None,
        )
        assert authorize_principal(principal, "operator", method="PATCH") is principal

        with pytest.raises(ApiError) as role_exc:
            authorize_principal(principal, "admin", method="GET")
        assert role_exc.value.status == 403
        assert role_exc.value.code == "forbidden"

        with pytest.raises(ApiError) as session_exc:
            authorize_principal(principal, "viewer", method="PUT", session_required=True)
        assert session_exc.value.status == 403
        assert session_exc.value.code == "session_required"

    def test_empty_scope_tuple_refuses_even_safe_reads(self) -> None:
        """An explicitly empty scope tuple grants no access at all."""
        principal = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="alice",
            token_id=uuid.UUID(int=4),
            token_name="broken",
            scopes=(),
        )
        with pytest.raises(ApiError) as exc:
            authorize_principal(principal, "viewer", method="GET")
        assert exc.value.status == 403
        assert exc.value.code == "forbidden"

    def test_session_principal_passes_session_required(self) -> None:
        """Interactive sessions pass session_required and enforce role checks."""
        principal = Principal(
            kind="session",
            role="admin",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="alice",
            session_id=uuid.UUID(int=5),
        )
        assert (
            authorize_principal(principal, "admin", method="POST", session_required=True)
            is principal
        )

    def test_operation_scope_allows_matching_scoped_token_on_post(self) -> None:
        """A named operation scope stands in place of read/write for scoped tokens (A-9)."""
        assert frozenset({"read"}) == VALID_TOKEN_SCOPES

        scoped_operator = Principal(
            kind="token",
            role="operator",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="sensor-owner",
            token_id=uuid.UUID(int=6),
            token_name="sensor-ingest",
            scopes=("env.write",),
        )
        assert (
            authorize_principal(scoped_operator, "operator", method="POST", scope="env.write")
            is scoped_operator
        )

        # Missing the named scope -> 403 forbidden.
        wrong_scope = Principal(
            kind="token",
            role="operator",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="sensor-owner",
            token_id=uuid.UUID(int=7),
            token_name="other-scope",
            scopes=("other.write",),
        )
        with pytest.raises(ApiError) as missing_exc:
            authorize_principal(wrong_scope, "operator", method="POST", scope="env.write")
        assert missing_exc.value.status == 403
        assert missing_exc.value.code == "forbidden"

        # Read-only token is refused on the scoped POST.
        read_only = Principal(
            kind="token",
            role="admin",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="admin",
            token_id=uuid.UUID(int=8),
            token_name="ro-admin",
            scopes=("read",),
        )
        with pytest.raises(ApiError) as ro_exc:
            authorize_principal(read_only, "operator", method="POST", scope="env.write")
        assert ro_exc.value.status == 403
        assert ro_exc.value.code == "forbidden"

        # Role rank still refuses a holder of the scope whose role is too low.
        scoped_viewer = Principal(
            kind="token",
            role="viewer",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="viewer",
            token_id=uuid.UUID(int=9),
            token_name="low-role-scoped",
            scopes=("env.write",),
        )
        with pytest.raises(ApiError) as rank_exc:
            authorize_principal(scoped_viewer, "operator", method="POST", scope="env.write")
        assert rank_exc.value.status == 403
        assert rank_exc.value.code == "forbidden"

        # Full-role token (scopes=None) and session pass when role rank allows.
        full_operator = Principal(
            kind="token",
            role="operator",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="op",
            token_id=uuid.UUID(int=10),
            token_name="full-op",
            scopes=None,
        )
        session_operator = Principal(
            kind="session",
            role="operator",
            owner_type="user",
            user_id=uuid.UUID(int=1),
            username="op",
            session_id=uuid.UUID(int=11),
        )
        assert (
            authorize_principal(full_operator, "operator", method="POST", scope="env.write")
            is full_operator
        )
        assert (
            authorize_principal(session_operator, "operator", method="POST", scope="env.write")
            is session_operator
        )


@pytest.mark.unit
class TestAuditRedaction:
    """Audit change payloads never persist secret-named keys."""

    def test_sanitize_changes_redacts_secret_keys_recursively(self) -> None:
        """Keys mentioning password/secret/token/setup_code/hash are replaced."""
        raw = {
            "role": "operator",
            "password": "fake-secret-value",
            "nested": {
                "api_token": "sst_fake",
                "setup_code_raw": "ABCD-EFGH",
                "password_hash": "$argon2id$fake",
                "display_name": "Field Lead",
            },
        }
        assert sanitize_changes(raw) == {
            "role": "operator",
            "password": "[redacted]",
            "nested": {
                "api_token": "[redacted]",
                "setup_code_raw": "[redacted]",
                "password_hash": "[redacted]",
                "display_name": "Field Lead",
            },
        }
        assert sanitize_changes(None) is None
        assert sanitize_changes({"tokens_revoked": 3, "password_reset": True}) == {
            "tokens_revoked": 3,
            "password_reset": True,
        }
        # String values under allowlisted counter names are still redacted defensively.
        assert sanitize_changes({"tokens_revoked": "sst_leaked"}) == {
            "tokens_revoked": "[redacted]",
        }

    def test_sanitize_changes_redacts_secrets_inside_lists(self) -> None:
        """Dicts nested inside lists/tuples have secret-named keys redacted too (R2-F7)."""
        raw = {
            "items": [
                {"password": "fake-leaked-password", "name": "ok"},
                [{"api_token": "sst_leaked", "count": 2}],
                "plain-string",
            ],
            "pairs": ({"secret_key": "fake-secret", "label": "kept"},),
        }
        assert sanitize_changes(raw) == {
            "items": [
                {"password": "[redacted]", "name": "ok"},
                [{"api_token": "[redacted]", "count": 2}],
                "plain-string",
            ],
            "pairs": ({"secret_key": "[redacted]", "label": "kept"},),
        }

    def test_sanitize_changes_reuses_api_redaction_rules_and_encrypted_values(self) -> None:
        """Keys and enc: values covered by api.redaction are redacted while benign keys stay."""
        raw = {
            "pass": "enc:abc",
            "api_key": "k",
            "authorization": "Bearer x",
            "cookie": "s=1",
            "passwd": "p1",
            "passphrase": "p2",
            "sas_url": "https://example.invalid/?sig=1",
            "endpoint": "enc:stored-secret",
            "values": ["plain", "enc:stored-in-list"],
            "nested": [{"key_file_pass": "p", "high_pass_hz": 15000}],
            "high_pass_hz": 15000,
            "sessions_revoked": 2,
            "tokens_revoked": 1,
            "password_reset": True,
        }
        assert sanitize_changes(raw) == {
            "pass": "[redacted]",
            "api_key": "[redacted]",
            "authorization": "[redacted]",
            "cookie": "[redacted]",
            "passwd": "[redacted]",
            "passphrase": "[redacted]",
            "sas_url": "[redacted]",
            "endpoint": "[redacted]",
            "values": ["plain", "[redacted]"],
            "nested": [{"key_file_pass": "[redacted]", "high_pass_hz": 15000}],
            "high_pass_hz": 15000,
            "sessions_revoked": 2,
            "tokens_revoked": 1,
            "password_reset": True,
        }

    def test_public_auth_package_exports_token_name_limit(self) -> None:
        """``silvasonic.api.auth`` re-exports ``API_TOKEN_NAME_MAX_LENGTH`` for Part 2 callers."""
        assert "API_TOKEN_NAME_MAX_LENGTH" in auth.__all__
        assert auth.API_TOKEN_NAME_MAX_LENGTH == 100
