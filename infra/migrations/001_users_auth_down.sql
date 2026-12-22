-- Rollback for 001_users_auth.sql. Drops the auth columns (token hashes are lost).
BEGIN;
SET search_path TO rag, public;

DROP INDEX IF EXISTS users_single_admin;
DROP INDEX IF EXISTS users_token_hash_key;
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users DROP COLUMN IF EXISTS token_rotated_at;
ALTER TABLE users DROP COLUMN IF EXISTS token_expires_at;
ALTER TABLE users DROP COLUMN IF EXISTS is_active;
ALTER TABLE users DROP COLUMN IF EXISTS token_hash;
ALTER TABLE users DROP COLUMN IF EXISTS role;

COMMIT;
