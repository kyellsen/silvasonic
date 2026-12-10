-- 0005: server-verified trusted browser devices (ADR-0034 §2, Q-7 #3),
-- auth_throttle scope refinement ('setup' replaces unused 'account_device', L-3),
-- and idempotent legacy non-Argon2id user cleanup for stations upgraded from
-- schema 4 (L-2).

-- Repeat 0004's exact non-Argon2id cleanup so stations upgraded from schema 4
-- with a re-seeded bcrypt admin row are cleaned automatically. Clear any
-- referencing detections.reviewed_by, sessions and api_tokens first because
-- migrations run with PRAGMA foreign_keys = OFF before PRAGMA foreign_key_check.
UPDATE detections
SET reviewed_by = NULL
WHERE reviewed_by IN (
    SELECT id FROM users WHERE password_hash NOT GLOB '$argon2id$*'
);

DELETE FROM sessions
WHERE user_id IN (
    SELECT id FROM users WHERE password_hash NOT GLOB '$argon2id$*'
);

DELETE FROM api_tokens
WHERE user_id IN (
    SELECT id FROM users WHERE password_hash NOT GLOB '$argon2id$*'
);

DELETE FROM users WHERE password_hash NOT GLOB '$argon2id$*';

CREATE TABLE trusted_devices (
    -- Server-issued trusted browser device tokens (ADR-0034 §2, Q-7 #3).
    -- The `silvasonic_device` cookie carries 32 random bytes; the database
    -- stores only its SHA-256 hex digest. A verified device skips the shared
    -- `account` and `ip` throttle buckets; consecutive failed sign-ins increment
    -- `failed_attempts` and the tenth deletes the row.
    token_hash TEXT NOT NULL PRIMARY KEY
        CONSTRAINT trusted_devices_token_hash_hex CHECK (
            length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'
        ),
    user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    failed_attempts INTEGER NOT NULL DEFAULT 0
        CONSTRAINT trusted_devices_failed_attempts_nonneg CHECK (failed_attempts >= 0),
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    expires_at INTEGER NOT NULL
) STRICT;

CREATE INDEX ix_trusted_devices_user_id ON trusted_devices (user_id, created_at);
CREATE INDEX ix_trusted_devices_expires_at ON trusted_devices (expires_at);
CREATE INDEX ix_trusted_devices_created_at ON trusted_devices (created_at);

-- Rebuild auth_throttle so scope reflects Q-7 #3 (no account_device rows) and
-- L-3 (explicit 'setup' scope cleared atomically when recover_admin issues a
-- fresh setup code).
CREATE TABLE new_auth_throttle (
    -- Sliding-window failed sign-in / setup attempt tracker (ADR-0034, Q-7 #3).
    -- Keys are SHA-256 digests of scope + identifier so usernames and IPs are
    -- not stored in plain text in the throttle table.
    key_hash TEXT NOT NULL PRIMARY KEY
        CONSTRAINT auth_throttle_key_hash_hex CHECK (
            length(key_hash) = 64 AND key_hash NOT GLOB '*[^0-9a-f]*'
        ),
    scope TEXT NOT NULL
        CONSTRAINT auth_throttle_scope_known CHECK (scope IN ('account', 'ip', 'setup')),
    failure_timestamps TEXT NOT NULL DEFAULT '[]'
        CONSTRAINT auth_throttle_timestamps_json CHECK (json_valid(failure_timestamps)),
    locked_until INTEGER,
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

INSERT INTO new_auth_throttle (key_hash, scope, failure_timestamps, locked_until, updated_at)
SELECT key_hash, scope, failure_timestamps, locked_until, updated_at
FROM auth_throttle
WHERE scope IN ('account', 'ip', 'setup');

DROP TABLE auth_throttle;
ALTER TABLE new_auth_throttle RENAME TO auth_throttle;

CREATE INDEX ix_auth_throttle_updated_at ON auth_throttle (updated_at);
CREATE INDEX ix_auth_throttle_scope ON auth_throttle (scope);
