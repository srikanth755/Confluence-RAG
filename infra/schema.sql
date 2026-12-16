-- Text questions asked by users (PostgreSQL)
CREATE TABLE IF NOT EXISTS user_inputs (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id  UUID        NOT NULL,
    question    TEXT        NOT NULL CHECK (length(btrim(question)) > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Fetch a session's most recent questions quickly
CREATE INDEX IF NOT EXISTS idx_user_inputs_session_created
    ON user_inputs (session_id, created_at DESC);
