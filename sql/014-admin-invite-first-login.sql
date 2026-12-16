-- Admin account invitation links and first-login password change.
-- Additive and idempotent. Apply before deploying code that reads these columns.

ALTER TABLE admin_users
    ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS admin_password_invites (
    id BIGSERIAL PRIMARY KEY,
    token_hash CHAR(64) NOT NULL UNIQUE,
    user_id BIGINT NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
    created_by_admin_id BIGINT REFERENCES admin_users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    CONSTRAINT admin_password_invites_token_hash_check CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT admin_password_invites_expiry_check CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS idx_admin_password_invites_user_active
    ON admin_password_invites(user_id, expires_at DESC)
    WHERE used_at IS NULL;
