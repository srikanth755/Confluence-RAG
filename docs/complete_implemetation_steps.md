# ATLAS-Enterprise-AI —  Step-by-Step Implementation Order


## 1 — Setup and infrastructure

1. **`requirements.txt`** — Define dependencies for FastAPI, LangGraph, boto3, Pinecone, PostgreSQL, and Rius instrumentation.
2. **`.env.example` → `.env`** — Configure AWS credentials, Bedrock models, S3 bucket, Pinecone, Render PostgreSQL, and Rius settings. Never commit `.env`.
3. **`app/config.py`** — Centralize environment-variable loading and application configuration.
4. **`infra/schema.sql`** — Define database tables for documents, chat history, HITL approvals, feedback, and audit events.
5. **`app/db.py`** — Configure PostgreSQL connections and database helpers.
6. **`scripts/init_db.py`** — Create and verify the database schema.
7. **`app/aws.py`** — Configure AWS clients (adaptive retries and timeouts), S3 operations, and the Bedrock calls: grounded `answer`, tool-calling `agent_step`, and the small `grade` call used by the planner and graders. (Embeddings are generated locally with BGE-M3; see `app/models.py`.)
8. **`app/vector.py`** — Implement Pinecone index creation, vector upsert, and similarity search.

## 2 — Document ingestion and RAG

9. **`worker/ingest.py`** — Download uploaded documents from S3, extract text, split into chunks, generate Bedrock embeddings, upsert vectors into Pinecone, and update document status in PostgreSQL. Explain how this function is invoked; a file in `worker/` does not run automatically.
10. **`app/rag.py`** — Re-exports `chat` from `app/graph.py`. The retrieval logic itself lives in the agent tools (step 28).
11. **`app/memory.py`** — Persist and retrieve conversation history from PostgreSQL.
12. **`app/gaurdrails/guardrails.py`** — Implement deterministic input/output checks for prompt injection, sensitive requests, and unsafe responses.
13. **`app/graph.py`** — Assemble the LangGraph agent: input check → plan → agent/tool loop → select → generate → answer check (with retry) → output check, with `ask_user` for clarifying questions (see section 6).

## 3 — Observability with GlassFlow Rius

14. **`app/observability.py`** — Configure optional Rius tracing, service name, API key, and privacy-safe defaults.
15. **`app/graph.py`** — Instrument LangGraph nodes to observe execution duration and errors (every node and tool is wrapped in an OpenTelemetry span).
16. **`app/aws.py` and `app/vector.py`** — Add traces around Bedrock calls and Pinecone operations.
17. **`worker/ingest.py`** — Trace document ingestion stages and failures.
18. **Rius dashboard** — Confirm traces arrive during test runs; never expose secrets or sensitive document contents in telemetry.

## 4 — FastAPI and user interface

19. **`app/main.py`** — Implement routes for presigned S3 upload, ingestion, documents, chat, approvals, and metrics. Connect the backend to the graph and ingestion workflow.
20. **`app/templates/index.html`** — Build the chat, document-upload, documents, approvals, and metrics views using the project's existing HTML/JS stack.
21. **`app/static/css/styles.css`** — Style the interface and constrain chat history to a fixed-height, vertically scrollable panel.
22. **`app/static/js/app.js`** — Wire API calls, presigned uploads, approval buttons, chat rendering, and auto-scroll to the latest message.

## 5 — Integration and validation

23. **Amazon S3 CORS** — Allow browser PUT uploads from the exact local origins, e.g. `http://127.0.0.1:8000` and `http://localhost:8000`.
24. **`tests/`** — Verify upload/ingestion, retrieval and citations, conversation memory, guardrails, HITL approval records, Rius traces, and scrollable chat behavior.
25. **`docs/SETUP.md` and `docs/RIUS_OBSERVABILITY.md`** — Document credentials, setup, privacy settings, testing, and troubleshooting.
26. **End-to-end demonstration** — Initialize the database, start FastAPI, upload a sample document, ask grounded questions, test memory/guardrails/HITL, and inspect traces in Rius.

## 6 — Agentic RAG

The question-answering flow is an agent rather than a fixed retrieve-then-generate pipeline. Architecture, tools, limits and settings are described in [AGENTIC_RAG.md](AGENTIC_RAG.md). Build order:

27. **`app/config.py` and `.env.example`** — Add the `AGENT_*` settings (steps, tool calls, deadline, planner, graders, retries, passage caps, history summary), `BEDROCK_AGENT_MODEL` / `BEDROCK_GRADER_MODEL`, `WEB_SEARCH_*`, and `AWS_MAX_ATTEMPTS` / `AWS_*_TIMEOUT`.
28. **`app/agent_tools.py`** — Implement the tools (`search_confluence`, `keyword_search`, `get_page`, `get_neighbor_chunks`, `find_documents`, `calculator`, `ask_user`, `web_search`), the retrieval grader, and `run_tool`, which injects the caller's identity, filters arguments and never raises.
29. **`app/vector.py`** — Add `accessible_chunk_ids` so tools that read Postgres can enforce the same ACL as the Pinecone filter.
30. **`app/aws.py`** — Add `agent_step` (Converse with tool use) and `grade`; configure boto3 retries and timeouts.
31. **`app/agent_planner.py`** — Implement `plan_question`, `grade_answer` and `summarize_history`; all fail open.
32. **`app/graph.py`** — Replace the linear retrieve/rerank/generate flow with the agent graph: `plan`, `agent`/`tools` loop, `select`, `generate`, `check_answer`/`retry`, `clarify`, `chitchat`/`out_of_scope`, a wall-clock deadline, and `run()`/`chat()` entry points (`input_checked` avoids a second input guardrail call).
33. **`app/memory.py`** — Summarise older conversation turns in `history()`; store the agent trace in `save_trace` and count agent tokens and latency in the totals.
34. **`infra/migrations/002_agent_trace.sql` (+ `_down`), `infra/schema.sql`, `scripts/migrate_agent_trace.py`** — Add and apply the `agent_trace` column on `rag.query_traces`.
35. **`app/main.py` and `app/static/js/app.js`** — Call `chat(..., input_checked=True)` after the API's own guardrail check; show a badge for `needs_clarification`.
36. **`app/ragas_eval.py`** — Run the agent through `app.graph.run` for end-to-end evaluation.
37. **`test/test_agent_graph.py`** — Offline tests for routing, the tool loop and its limits, each tool's ACL and safety, retry, the deadline, fail-open graders and the boto3 configuration.
38. **Docs and README** — Describe the agentic flow, its settings, deployment notes and failure behaviour.
