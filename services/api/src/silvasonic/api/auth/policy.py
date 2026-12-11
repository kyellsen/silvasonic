"""Roles, authenticated principal and unified authorization check (ADR-0034, B1-F12).

Roles are stored and compared as strings via :data:`ROLE_RANK` so additional
roles can be added without redesigning the auth layer.  :func:`authorize_principal`
is the single guard function that enforces interactive-session requirements,
personal/station API token scopes (``None`` for full role vs ``("read",)`` for
read-only), and minimum role rank.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models.system import User

#: HTTP methods considered read-only / safe for token scope enforcement.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: HTTP methods considered unsafe for CSRF and read-only token scope checks.
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Valid explicit scope restrictions on personal API tokens (``None`` = full role).
VALID_TOKEN_SCOPES = frozenset({"read"})

#: Ordered role ranks — extensible string enum, never a fixed ``is_admin`` boolean.
ROLE_RANK: dict[str, int] = {
    "public": 0,
    "viewer": 1,
    "operator": 2,
    "admin": 3,
}

#: Roles that may be assigned to user accounts and API tokens (excludes ``public``).
ASSIGNABLE_ROLES: frozenset[str] = frozenset(role for role in ROLE_RANK if role != "public")


def role_allows(actual: str, required: str) -> bool:
    """Return ``True`` if *actual* role satisfies *required* role."""
    actual_rank = ROLE_RANK.get(actual, -1)
    required_rank = ROLE_RANK.get(required, 999)
    return actual_rank >= required_rank


def min_role(first: str, second: str) -> str:
    """Return the lower-privileged of two roles."""
    return first if ROLE_RANK.get(first, -1) <= ROLE_RANK.get(second, -1) else second


@dataclass(frozen=True)
class Principal:
    """Authenticated caller resolved from a session cookie or Bearer token."""

    kind: Literal["session", "token"]
    role: str
    owner_type: Literal["user", "station"]
    user_id: uuid.UUID | None = None
    username: str | None = None
    session_id: uuid.UUID | None = None
    token_id: uuid.UUID | None = None
    token_name: str | None = None
    scopes: tuple[str, ...] | None = None
    user: User | None = None

    @property
    def actor_type(self) -> Literal["user", "token"]:
        """Audit actor type corresponding to this principal."""
        return "user" if self.kind == "session" else "token"

    @property
    def actor_id(self) -> str | None:
        """Audit actor identifier (user UUID or token UUID)."""
        if self.kind == "session" and self.user_id is not None:
            return str(self.user_id)
        if self.kind == "token" and self.token_id is not None:
            return str(self.token_id)
        return None

    @property
    def actor_name(self) -> str | None:
        """Human-readable audit actor name (username or token name)."""
        if self.kind == "session":
            return self.username
        return self.token_name


def authorize_principal(
    principal: Principal,
    required_role: str,
    *,
    method: str = "GET",
    scope: str | None = None,
    session_required: bool = False,
) -> Principal:
    """Authorize *principal* against role, interactive-session and token scope rules (B1-F12, A-9).

    Part 2 route guards call this function directly so session-only checks,
    operation/read-only token scope restrictions, and role ceilings are enforced
    in one place for both HTTP routes and unit/integration tests.

    When *scope* is provided, a token whose ``scopes`` is a list must hold
    *scope* (replacing the default read/write method check for that operation),
    while full-role tokens (``scopes is None``) and interactive sessions pass
    the scope check.  Role rank is always enforced.
    """
    if session_required and principal.kind != "session":
        raise ApiError(
            403,
            "session_required",
            "This operation requires an interactive browser session; API tokens are not accepted.",
        )

    if principal.kind == "token" and principal.scopes is not None:
        if scope is not None:
            if scope not in principal.scopes:
                raise ApiError(
                    403,
                    "forbidden",
                    f"This API token lacks the required {scope!r} scope.",
                )
        else:
            verb = method.upper()
            if verb in SAFE_METHODS:
                if "read" not in principal.scopes:
                    raise ApiError(
                        403,
                        "forbidden",
                        "This API token lacks the required read scope.",
                    )
            elif "write" not in principal.scopes:
                raise ApiError(
                    403,
                    "forbidden",
                    "This API token is restricted to read-only operations.",
                )

    if not role_allows(principal.role, required_role):
        raise ApiError(
            403,
            "forbidden",
            f"This operation requires the {required_role!r} role.",
        )

    return principal
