-- =====================================================================
-- Confluence RAG: Postgres schema (AWS RDS / Aurora PostgreSQL 13+)
--
-- Postgres owns everything EXCEPT the vectors:
--   1. Source registry    : documents, chunks, ingestion_runs
--   2. Chat + memory      : users, conversations, messages, user_memories
--   3. Logging / tracing  : query_traces, retrieved_chunks, feedback
--
-- Link to Pinecone: chunks.chunk_id == Pinecone vector id.
-- =====================================================================

BEGIN;

CREATE SCHEMA IF NOT EXISTS rag;
SET search_path TO rag, public;

-- ---------------------------------------------------------------------
-- Enums
-- ---------------------------------------------------------------------
CREATE TYPE doc_status     AS ENUM ('pending', 'ingested', 'failed', 'deleted');
CREATE TYPE run_status     AS ENUM ('running', 'succeeded', 'partial', 'failed');
CREATE TYPE message_role   AS ENUM ('system', 'user', 'assistant', 'tool');
CREATE TYPE trace_status   AS ENUM ('ok', 'no_results', 'error');

-- Keeps updated_at current on UPDATE.
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- =====================================================================
-- 1. SOURCE REGISTRY (what is in Pinecone, and where it came from)
-- =====================================================================

-- One row per ingestion job (manual run, nightly sync, re-index).
CREATE TABLE ingestion_runs (
  run_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  trigger           text        NOT NULL DEFAULT 'manual',   -- manual | scheduled | reindex
  status            run_status  NOT NULL DEFAULT 'running',
  embedding_model   text        NOT NULL,                    -- e.g. text-embedding-3-small
  embedding_dim     int         NOT NULL,
  chunking_config   jsonb       NOT NULL DEFAULT '{}'::jsonb, -- {"strategy":"heading","max_tokens":500,"overlap":50}
  pinecone_index    text        NOT NULL,
  pinecone_namespace text       NOT NULL,
  docs_seen         int         NOT NULL DEFAULT 0,
  docs_changed      int         NOT NULL DEFAULT 0,
  chunks_upserted   int         NOT NULL DEFAULT 0,
  chunks_deleted    int         NOT NULL DEFAULT 0,
  errors            jsonb       NOT NULL DEFAULT '[]'::jsonb,  -- [{"page_id":"..","error":".."}]
  started_at        timestamptz NOT NULL DEFAULT now(),
  finished_at       timestamptz
);

-- One row per Confluence page.
CREATE TABLE documents (
  document_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  confluence_page_id text        NOT NULL UNIQUE,
  space_key          text,
  title              text        NOT NULL,
  url                text,
  source_file        text,                       -- s3://bucket/key of the stored page.html
  confluence_version int,                        -- page version number from Confluence
  author             text,
  labels             text[]      NOT NULL DEFAULT '{}',
  content_hash       text        NOT NULL,       -- sha256 of cleaned text; skip re-embed if unchanged
  char_count         int,
  chunk_count        int         NOT NULL DEFAULT 0,
  status             doc_status  NOT NULL DEFAULT 'pending',
  last_error         text,
  source_updated_at  timestamptz,                -- last modified in Confluence
  last_run_id        uuid REFERENCES ingestion_runs(run_id) ON DELETE SET NULL,
  ingested_at        timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX documents_space_idx  ON documents (space_key);
CREATE INDEX documents_status_idx ON documents (status);
CREATE TRIGGER documents_updated_at BEFORE UPDATE ON documents
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- One row per chunk = one Pinecone vector.
-- chunk_id format: '<confluence_page_id>#<chunk_index zero-padded to 4>'  e.g. '123456#0007'
CREATE TABLE chunks (
  chunk_id          text PRIMARY KEY,            -- == Pinecone vector id
  document_id       uuid NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
  chunk_index       int  NOT NULL,
  heading_path      text,                        -- 'Onboarding > VPN setup > Mac'
  content           text NOT NULL,               -- full chunk text (source of truth for citations / re-embedding)
  token_count       int,
  content_hash      text NOT NULL,
  embedding_model   text NOT NULL,
  pinecone_namespace text NOT NULL,
  run_id            uuid REFERENCES ingestion_runs(run_id) ON DELETE SET NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_id, chunk_index)
);
CREATE INDEX chunks_document_idx ON chunks (document_id);
-- Optional keyword fallback / debugging search over chunk text.
CREATE INDEX chunks_fts_idx ON chunks USING gin (to_tsvector('english', content));

-- =====================================================================
-- 2. CHAT + MEMORY
-- =====================================================================

CREATE TABLE users (
  user_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_id  text UNIQUE,                       -- id from your auth provider (Cognito, SSO, ...)
  email        text UNIQUE,
  display_name text,
  preferences  jsonb NOT NULL DEFAULT '{}'::jsonb, -- {"answer_style":"concise"}
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz,                       -- also the throttled "last token use" time

  -- Authentication / authorization (see docs/AUTH_ADMIN_AND_MEMBERS.md)
  role             text NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
  token_hash       text,                          -- SHA-256 of the bearer token; the token itself is never stored
  is_active        boolean NOT NULL DEFAULT true, -- false = disabled, history is kept
  token_expires_at timestamptz,                   -- null = no expiry
  token_rotated_at timestamptz
);
CREATE UNIQUE INDEX users_token_hash_key ON users (token_hash) WHERE token_hash IS NOT NULL;
CREATE UNIQUE INDEX users_single_admin   ON users (role)       WHERE role = 'admin';   -- exactly one admin

-- A chat session. `summary` is the rolling short-term memory:
-- older turns get summarised here so the prompt stays small.
CREATE TABLE conversations (
  conversation_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id           uuid REFERENCES users(user_id) ON DELETE CASCADE,
  title             text,
  summary           text,
  summary_upto_msg  bigint,                       -- last message_id folded into summary
  is_archived       boolean NOT NULL DEFAULT false,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversations_user_idx ON conversations (user_id, updated_at DESC);
CREATE TRIGGER conversations_updated_at BEFORE UPDATE ON conversations
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Every turn. Load the last N rows per conversation for chat history.
CREATE TABLE messages (
  message_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  conversation_id   uuid NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
  role              message_role NOT NULL,
  content           text NOT NULL,
  citations         jsonb NOT NULL DEFAULT '[]'::jsonb,  -- assistant only: [{"chunk_id":"..","title":"..","url":".."}]
  token_count       int,
  created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_conversation_idx ON messages (conversation_id, message_id);

ALTER TABLE conversations
  ADD CONSTRAINT conversations_summary_msg_fk
  FOREIGN KEY (summary_upto_msg) REFERENCES messages(message_id) ON DELETE SET NULL;

-- Long-term memory: facts about a user that outlive one conversation
-- ("works on the payments team", "prefers bullet answers").
CREATE TABLE user_memories (
  memory_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id            uuid NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  content            text NOT NULL,
  category           text,                       -- preference | profile | fact
  importance         smallint NOT NULL DEFAULT 1 CHECK (importance BETWEEN 1 AND 5),
  source_message_id  bigint REFERENCES messages(message_id) ON DELETE SET NULL,
  is_active          boolean NOT NULL DEFAULT true,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  expires_at         timestamptz
);
CREATE INDEX user_memories_user_idx ON user_memories (user_id) WHERE is_active;
CREATE TRIGGER user_memories_updated_at BEFORE UPDATE ON user_memories
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- =====================================================================
-- 3. LOGGING / OBSERVABILITY
-- =====================================================================

-- One row per question answered: the full RAG pipeline for that turn.
CREATE TABLE query_traces (
  trace_id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id      uuid REFERENCES conversations(conversation_id) ON DELETE SET NULL,
  user_message_id      bigint REFERENCES messages(message_id) ON DELETE SET NULL,
  assistant_message_id bigint REFERENCES messages(message_id) ON DELETE SET NULL,
  user_id              uuid REFERENCES users(user_id) ON DELETE SET NULL,

  -- retrieval
  original_query       text NOT NULL,
  rewritten_query      text,                     -- standalone query after using chat history
  embedding_model      text,
  pinecone_index       text,
  pinecone_namespace   text,
  top_k                int,
  metadata_filter      jsonb,                    -- filter sent to Pinecone
  reranker_model       text,

  -- generation
  llm_model            text,
  prompt_tokens        int,
  completion_tokens    int,
  cost_usd             numeric(10,6),

  -- timings (ms)
  embed_latency_ms     int,
  retrieval_latency_ms int,
  rerank_latency_ms    int,
  llm_latency_ms       int,
  total_latency_ms     int,

  status               trace_status NOT NULL DEFAULT 'ok',
  error_message        text,
  app_version          text,
  agent_trace          jsonb,                    -- agentic mode: intent, tool calls, answer grade (migration 002)
  created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX query_traces_created_idx     ON query_traces (created_at DESC);
CREATE INDEX query_traces_conversation_idx ON query_traces (conversation_id);
CREATE INDEX query_traces_status_idx       ON query_traces (status) WHERE status <> 'ok';

-- What Pinecone returned for each trace, and what actually went into the prompt.
-- chunk_id is NOT a foreign key on purpose: logs must survive re-indexing.
CREATE TABLE retrieved_chunks (
  trace_id        uuid NOT NULL REFERENCES query_traces(trace_id) ON DELETE CASCADE,
  rank            int  NOT NULL,                  -- 1 = best
  chunk_id        text NOT NULL,
  document_id     uuid,
  vector_score    real,                           -- Pinecone similarity
  rerank_score    real,
  used_in_prompt  boolean NOT NULL DEFAULT false,
  cited_in_answer boolean NOT NULL DEFAULT false,
  PRIMARY KEY (trace_id, rank)
);
CREATE INDEX retrieved_chunks_chunk_idx ON retrieved_chunks (chunk_id);

-- Thumbs up/down from users; drives evaluation.
CREATE TABLE feedback (
  feedback_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  message_id    bigint NOT NULL REFERENCES messages(message_id) ON DELETE CASCADE,
  trace_id      uuid REFERENCES query_traces(trace_id) ON DELETE SET NULL,
  user_id       uuid REFERENCES users(user_id) ON DELETE SET NULL,
  rating        smallint NOT NULL CHECK (rating IN (-1, 1)),
  reason        text,                             -- wrong_answer | not_found | outdated | other
  comment       text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (message_id, user_id)
);

COMMIT;
