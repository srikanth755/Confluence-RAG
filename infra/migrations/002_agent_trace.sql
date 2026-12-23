-- Migration 002: per-question agent trace on rag.query_traces.
-- Idempotent. Roll back with 002_agent_trace_down.sql.
-- agent_trace holds the planner intent, each tool call (name, args, latency, hits, retrieval grade),
-- step/tool counts, the answer grade and answer retry count for one question.
BEGIN;
SET search_path TO rag, public;

ALTER TABLE query_traces ADD COLUMN IF NOT EXISTS agent_trace jsonb;

COMMIT;
