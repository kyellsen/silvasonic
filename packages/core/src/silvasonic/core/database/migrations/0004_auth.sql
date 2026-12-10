-- 0004: station authentication, three extensible roles, sessions, API tokens,
-- sliding-window login throttle, audit log and legacy hash removal (ADR-0034).

-- Remove legacy non-Argon2id users (such as the v0.9.2 AuthSeeder bcrypt admin)
-- so an upgraded station enters setup mode instead of locking out its owner
-- (B1-F2). Clear any detections.reviewed_by referencing those removed rows first
-- so PRAGMA foreign_key_check stays clean; real v0.9.2 stations have NULL there.
UPDATE detections
SET reviewed_by = NULL
WHERE reviewed_by IN (
    SELECT id FROM users WHERE password_hash NOT GLOB '$argon2id$*'
);

DELETE FROM users WHERE password_hash NOT GLOB '$argon2id$*';

ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'viewer'
    CONSTRAINT users_role_known CHECK (role IN ('viewer', 'operator', 'admin'));
ALTER TABLE users ADD COLUMN display_name TEXT;
ALTER TABLE users ADD COLUMN language TEXT;
ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0
    CONSTRAINT users_totp_enabled_bool CHECK (totp_enabled IN (0, 1));
ALTER TABLE users ADD COLUMN last_login_at INTEGER;

CREATE TABLE sessions (
    -- Server-side browser sessions (ADR-0034). The cookie carries 32 random
    -- bytes; the database holds only its SHA-256 hex digest.
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    token_hash TEXT NOT NULL UNIQUE
        CONSTRAINT sessions_token_hash_hex CHECK (
            length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'
        ),
    user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    auth_method TEXT NOT NULL DEFAULT 'password',
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    last_used_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    expires_at INTEGER NOT NULL,
    user_agent TEXT,
    client_ip TEXT
) STRICT;

CREATE INDEX ix_sessions_user_id ON sessions (user_id);
CREATE INDEX ix_sessions_expires_at ON sessions (expires_at);
CREATE INDEX ix_sessions_last_used_at ON sessions (last_used_at);

CREATE TABLE api_tokens (
    -- Revocable Bearer API tokens (`sst_` + 32 random bytes, ADR-0034).
    -- Personal tokens belong to a user; the fleet-agent token is owned by the
    -- station itself (`owner_type = 'station'`, `user_id IS NULL`, §5.2).
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE
        CONSTRAINT api_tokens_token_hash_hex CHECK (
            length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'
        ),
    token_prefix TEXT NOT NULL,
    owner_type TEXT NOT NULL DEFAULT 'user'
        CONSTRAINT api_tokens_owner_type_known CHECK (owner_type IN ('user', 'station')),
    user_id TEXT REFERENCES users (id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CONSTRAINT api_tokens_role_known CHECK (role IN ('viewer', 'operator', 'admin')),
    -- NULL: full permissions of the role; JSON array e.g. ["read"] restricts further
    scopes TEXT
        CONSTRAINT api_tokens_scopes_json CHECK (scopes IS NULL OR json_valid(scopes)),
    created_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    expires_at INTEGER,
    last_used_at INTEGER,
    revoked_at INTEGER,
    CONSTRAINT api_tokens_owner_user CHECK ((owner_type = 'user') = (user_id IS NOT NULL))
) STRICT;

CREATE INDEX ix_api_tokens_user_id ON api_tokens (user_id);
CREATE INDEX ix_api_tokens_owner_type ON api_tokens (owner_type);

CREATE TABLE auth_throttle (
    -- Sliding-window failed sign-in / setup attempt tracker (ADR-0034).
    -- Keys are SHA-256 digests of scope + identifier so usernames and IPs are
    -- not stored in plain text in the throttle table.
    key_hash TEXT NOT NULL PRIMARY KEY
        CONSTRAINT auth_throttle_key_hash_hex CHECK (
            length(key_hash) = 64 AND key_hash NOT GLOB '*[^0-9a-f]*'
        ),
    scope TEXT NOT NULL
        CONSTRAINT auth_throttle_scope_known CHECK (scope IN ('account_device', 'account', 'ip')),
    failure_timestamps TEXT NOT NULL DEFAULT '[]'
        CONSTRAINT auth_throttle_timestamps_json CHECK (json_valid(failure_timestamps)),
    locked_until INTEGER,
    updated_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;

CREATE INDEX ix_auth_throttle_updated_at ON auth_throttle (updated_at);

CREATE TABLE audit_log (
    -- Append-only record of sign-ins, failures and mutations (ADR-0034),
    -- bounded by retention (365 days and at most 100,000 rows, oldest first).
    id TEXT NOT NULL PRIMARY KEY DEFAULT (lower(
        printf('%012x', CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))
        || '7' || substr(hex(randomblob(2)), 2, 3)
        || substr('89ab', 1 + abs(random()) % 4, 1) || substr(hex(randomblob(2)), 2, 3)
        || hex(randomblob(6))
    )),
    occurred_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER)),
    actor_type TEXT NOT NULL
        CONSTRAINT audit_log_actor_type_known CHECK (actor_type IN ('user', 'token', 'system', 'fleet')),
    actor_id TEXT,
    actor_name TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    outcome TEXT NOT NULL
        CONSTRAINT audit_log_outcome_known CHECK (outcome IN ('success', 'denied', 'failed')),
    client_ip TEXT,
    request_id TEXT,
    changes TEXT
        CONSTRAINT audit_log_changes_json CHECK (changes IS NULL OR json_valid(changes))
) STRICT;

CREATE INDEX ix_audit_log_occurred_at ON audit_log (occurred_at DESC, id DESC);
CREATE INDEX ix_audit_log_actor_id ON audit_log (actor_id, occurred_at DESC, id DESC);
CREATE INDEX ix_audit_log_action ON audit_log (action, occurred_at DESC, id DESC);

CREATE TABLE spent_setup_codes (
    -- SHA-256 hex digests of normalized setup codes already accepted by a
    -- committed station claim (ADR-0034 §5.1).  Prevents replay of a code file
    -- that stayed on disk (for example on a :ro bind mount) if the station
    -- later loses its last active administrator.  Never pruned.
    code_hash TEXT NOT NULL PRIMARY KEY
        CONSTRAINT spent_setup_codes_hash_hex CHECK (
            length(code_hash) = 64 AND code_hash NOT GLOB '*[^0-9a-f]*'
        ),
    spent_at INTEGER NOT NULL
        DEFAULT (CAST((julianday('now') - 2440587.5) * 86400000000 AS INTEGER))
) STRICT;
