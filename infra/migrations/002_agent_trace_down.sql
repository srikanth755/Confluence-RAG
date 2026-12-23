-- Roll back migration 002 (drops the stored agent traces).
BEGIN;
SET search_path TO rag, public;

ALTER TABLE query_traces DROP COLUMN IF EXISTS agent_trace;

COMMIT;
