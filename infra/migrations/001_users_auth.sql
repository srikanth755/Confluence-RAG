-- Migration 001: authentication columns on rag.users.
-- Idempotent: safe to run more than once. Roll back with 001_users_auth_down.sql.
-- Adds role, token_hash, is_active, token_expires_at, token_rotated_at and the
-- indexes that enforce unique tokens and a single admin.
BEGIN;
SET search_path TO rag, public;

ALTER TABLE users ADD COLUMN IF NOT EXISTS role             text NOT NULL DEFAULT 'member';
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_hash       text;
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active        boolean NOT NULL DEFAULT true;
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_expires_at timestamptz;
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_rotated_at timestamptz;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint
                 WHERE conname = 'users_role_check' AND conrelid = 'rag.users'::regclass) THEN
    ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('admin', 'member'));
  END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS users_token_hash_key ON users (token_hash) WHERE token_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_single_admin   ON users (role)       WHERE role = 'admin';

COMMIT;
