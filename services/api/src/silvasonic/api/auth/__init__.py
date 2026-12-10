"""Station API sign-in core: credentials, setup, recovery and retention (ADR-0034).

Part 1 provides all database-backed primitives below HTTP routing so routes and
middleware in Part 2 compose them without duplicating security logic.
"""

from silvasonic.api.auth.crypto import (
    API_TOKEN_PREFIX,
    ARGON2_HASH_LEN,
    ARGON2_MEMORY_COST_KIB,
    ARGON2_PARALLELISM,
    ARGON2_SALT_LEN,
    ARGON2_TIME_COST,
    COMMON_PASSWORDS,
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    constant_time_equal,
    generate_api_token,
    generate_device_id,
    generate_session_token,
    hash_password,
    hash_password_sync,
    hash_token,
    needs_rehash,
    validate_password_policy,
    verify_dummy_password,
    verify_password,
    verify_password_sync,
)

__all__ = [
    "API_TOKEN_PREFIX",
    "ARGON2_HASH_LEN",
    "ARGON2_MEMORY_COST_KIB",
    "ARGON2_PARALLELISM",
    "ARGON2_SALT_LEN",
    "ARGON2_TIME_COST",
    "COMMON_PASSWORDS",
    "PASSWORD_MAX_LENGTH",
    "PASSWORD_MIN_LENGTH",
    "constant_time_equal",
    "generate_api_token",
    "generate_device_id",
    "generate_session_token",
    "hash_password",
    "hash_password_sync",
    "hash_token",
    "needs_rehash",
    "validate_password_policy",
    "verify_dummy_password",
    "verify_password",
    "verify_password_sync",
]
