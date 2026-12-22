# Error handling, file by file

This document describes how every source file in Confluence-RAG detects, converts, logs, swallows or propagates errors. It was written from the code as it stands today; line numbers are given where they help you find the code.

Contents

1. [Overview and design rules](#1-overview-and-design-rules)
2. [HTTP error contract (what the browser sees)](#2-http-error-contract)
3. [`app/` package](#3-app-package)
4. [`worker/` package](#4-worker-package)
5. [`scripts/`, `test/` and root helpers](#5-scripts-test-and-root-helpers)
6. [Evaluation metrics modules](#6-evaluation-metrics-modules)
7. [Front end: `app/static/js/app.js`](#7-front-end)
8. [Docker, CI/CD and scheduled sync](#8-docker-cicd-and-scheduled-sync)
9. [Failure scenarios end to end](#9-failure-scenarios-end-to-end)
10. [Known gaps found while writing this](#10-known-gaps-found-while-writing-this)

---

## 1. Overview and design rules

The code follows a small number of recurring patterns. Knowing them makes the per-file sections quicker to read.

| Pattern | Where it is used | Effect |
|---|---|---|
| **Fail early on missing config** | `db.check_settings`, `aws.client`, `storage._bucket`, `vector.index/_client`, `confluence._config` | Raises `ValueError` / `RuntimeError` naming the missing setting. |
| **Retry with a fixed delay** | `db.get_pool` (3 attempts, 5 s apart), `vector.index` (polls readiness every 3 s) | Rides out a database or index that is still starting. |
| **Graceful degradation (swallow and fall back)** | `models.rerank`, `aws_guardrails._check` (fail-open), `memory.save_trace`, `main._warm_models`, `vector.list_projects` | A non-essential component failing must not break the user's request. |
| **Translate to a generic HTTP error** | `main.ready` (503), `main.ingest`, `main.delete_document_endpoint`, `main._pinecone_call` (502), guardrail block (400) | Internal details are hidden from the client; the original exception is chained with `from exc`. |
| **Record and re-raise** | `observability.trace`, `worker.ingest.ingest_html_file` | Error is stored (span status, `failed` row) and then raised again. |
| **Collect per-item errors and continue** | `worker.sync.sync_all`, `retieval_eval_metrics`, `test_db_concurrency.worker`, `run_guardrail_eval.aws_guard` | One bad page or row does not stop a batch; failures are summarised at the end. |
| **Let it propagate** | Most DB helpers in `memory.py`, `storage.py`, `confluence.py`, `aws.answer` | The caller (or FastAPI's default handler, which returns 500) deals with it. |

Two things to keep in mind:

- There is **no global exception handler** in `main.py`. Anything not caught or converted to `HTTPException` becomes FastAPI's default `500 Internal Server Error` with the traceback logged by uvicorn.
- `functools.lru_cache` does not cache exceptions. `get_pool()`, `vector.index()`, `models._embedder()` and `aws.client()` therefore retry from scratch on the next call after a failure. It **does** cache return values, which matters for `aws_guardrails.check_input` (see 3.12).

---

## 2. HTTP error contract

| Status | Raised by | When | Body detail |
|---|---|---|---|
| 400 | `main.ask`, `guardrails.check_input` | Input blocked by the regex or Bedrock guardrail | `Input guardrail blocked this request (<reason>).` |
| 422 | FastAPI / Pydantic | Request body, path or query fails validation (see table below) | FastAPI's list-of-errors structure |
| 502 | `main.ingest` | Any exception during `ingest_page` | `Ingestion failed. Check server logs and document status.` |
| 502 | `main.delete_document_endpoint` | Any exception during `delete_page` | `Delete failed. Check server logs.` |
| 502 | `main._pinecone_call` | Any exception from a Pinecone helper | `Pinecone request failed. Check server logs.` |
| 503 | `main.ready` | `SELECT 1` fails for any reason | `Database unavailable` |
| 401 | `auth.current_principal` | Missing, malformed, unknown, disabled or expired bearer token | `Authentication required or token invalid.` (same text for every cause) |
| 403 | `auth.require_role` | Valid user without the required role (members on admin routes) | `You do not have permission to do this.` |
| 404 | `main.ask`, `conversation_messages`, `feedback` | Conversation or message does not exist **or belongs to someone else** | `Conversation not found.` / `Message not found.` |
| 404, 400, 409 | admin user routes | Unknown user; admin disable/rotate attempt; duplicate `external_id` or email | `User not found.` / `The admin cannot be disabled.` / `A user with this id or email already exists.` |
| 429 | `auth.current_principal` | Too many failed token lookups from one address (default 20 per minute) | `Too many failed attempts. Try again later.` |
| 502 | `main.ask` | Bedrock, Pinecone or any non-database failure while answering | `The assistant could not complete the request. Try again shortly.` |
| 503 | `main.ask`, `feedback`, `documents`, `metrics`, `conversation_messages`, `auth.current_principal`, admin user routes | `psycopg.Error` or pool timeout | `Service temporarily unavailable. Try again shortly.` |
| 500 | uvicorn default | Anything not listed above (for example a bug) | Generic server error |

Validation rules that produce 422 (declared in `app/main.py`):

| Model / parameter | Rule |
|---|---|
| `Ask.question` | 3 to 2000 characters |
| `Ask.conversation_id` | Must be a valid UUID if given |
| `Ingest.page_id` | `^\d{1,20}$` |
| `delete_document_endpoint` `page_id` path parameter | `^\d{1,20}$` |
| `Feedback.message_id` | Integer |
| `Feedback.trace_id` | UUID or null |
| `Feedback.rating` | -1, 0 or 1 |
| `Feedback.reason` | `wrong_answer`, `not_found`, `outdated`, `other` or null |
| `Feedback.comment` | At most 500 characters |
| `VectorRecord.id` | 1 to 512 characters |
| `VectorRecord.values` | At least one float |
| `UpsertBody.tenant` / `SearchBody.tenant` | 1 to 64 characters |
| `UpsertBody.records` | 1 to 100 records |
| `SearchBody.vector` | At least one float |
| `SearchBody.limit` | 1 to 50 |
| `conversation_messages` `conversation_id` | Must be a valid UUID |

---

## 3. `app/` package

### 3.1 `app/main.py`: API layer

**Startup: `_warm_models` (lines 23-31)**
Loads the BGE embedder and reranker in a daemon thread. The thread body is wrapped in `try/except Exception` and calls `logging.getLogger(__name__).exception('Model warmup failed')`. A failed warmup is logged and otherwise ignored; the first real request will try to load the models again (because `lru_cache` does not store exceptions).

**`GET /health/live`**
No error handling needed; returns `{'status': 'alive'}`. Used by the Docker `HEALTHCHECK` and the CI "Verify Deployment" step.

**`GET /health/ready` (lines 70-77)**
Opens a pooled connection and runs `SELECT 1`. Any `Exception` (pool timeout, missing settings `ValueError`, `psycopg.Error`) is converted to `HTTPException(503, 'Database unavailable')` with `from exc` so the cause is preserved in the chain. Nothing is logged here, but `db.get_connection` already prints `[ERROR] Database operation failed: ...` for pool and psycopg errors.

**`POST /api/documents/ingest` (lines 80-86)**
`try: ingest_page(...) except Exception as exc: raise HTTPException(502, ...) from exc`.
- All failures collapse into the same 502; the client cannot tell a Confluence 404 from a Pinecone outage.
- The message tells the user to "check server logs", but only failures that happen **inside** `ingest_html_file` are logged (with `log.exception`). Failures in `get_page_details`, `fetch_page` (Confluence API, S3 upload) and the "already ingested" lookup raise before that function runs and are not logged anywhere by the app.
- Document state for failures inside `ingest_html_file` is recorded in the database (`rag.documents.status='failed'`, `last_error`), which is what "document status" in the message refers to.

**`DELETE /api/documents/{page_id}` (lines 89-95)**
Same shape: any exception from `delete_page` becomes `HTTPException(502, 'Delete failed. Check server logs.')`. `delete_page` itself logs nothing, so there is no application log line for the underlying cause.

**`GET /api/documents`, `GET /api/admin/metrics`, `GET /api/conversations/{id}/messages`, `POST /api/feedback`**
Database failures (`psycopg.Error`, pool timeout) are caught, logged with `log.exception` and returned as 503 with a generic message. `conversation_messages` returns 404 for a conversation that does not exist or is not the caller's (the admin may read any). `POST /api/feedback` first calls `memory.check_feedback_target`: the message must be in one of the caller's conversations and a given `trace_id` must belong to that message, otherwise 404. That removes the old foreign-key 500.

**Authentication and authorization (all routes except `/`, `/health/*`)**
`auth.current_principal` is a FastAPI dependency on every other route. It returns 401 for a bad token, 429 after repeated failures from one address, and 503 if the database is down. `auth.require_admin` returns 403 for members. See `docs/AUTH_ADMIN_AND_MEMBERS.md`.

**Startup: `_auth_startup`**
Calls `auth.validate_startup_config()`, which raises `RuntimeError` (the app does not start) if `AUTH_ENABLED=false` outside `APP_ENV=dev`, or if `ADMIN_TOKEN_HASH` is missing or not a 64-character hex digest. It then tries `auth.bootstrap_admin()`; a database failure there is logged and retried on the first request.

**`POST /api/chat` (lines 108-125)**
Sequence and what happens when each step fails:

| Step | Failure behaviour |
|---|---|
| Pydantic validation of `Ask` | 422 |
| `classify_input(question)` (regex, then Bedrock) | Returns a reason string -> `HTTPException(400, 'Input guardrail blocked this request (<reason>).')`. Bedrock API errors are handled inside `aws_guardrails._check` (fail-open by default) and do not reach here. |
| `ensure_conversation` | Another user's `conversation_id` -> 404. DB error -> 503. |
| `history`, `chat(p, question, history)` (the LangGraph run) | Caught: database errors -> 503, everything else (embedding, Pinecone, Bedrock, output guardrail) -> 502 with a generic message. The full exception is logged and a trace with `status='error'` is saved. A second input check inside the graph (`graph.guard`) can also raise the same 400 `HTTPException`. |
| Output guardrail replacement | Not an exception: if `result['answer']` equals the fixed blocked message, status is set to `guardrail_blocked` and `sources` is emptied. The match is a string comparison, so it depends on the message in `guardrails.check_output` staying identical. |
| `save_turn` | Caught with the step above: DB error -> 503 (the answer was generated but is lost to the client). |
| `save_trace` | Never raises (see 3.6). If it fails, `trace_id` is `None` in the response. |

If the answering step fails, the conversation row already exists (created by `ensure_conversation`) and an error trace is written, but the question is not saved as a message. The identity used for retrieval and ACLs is the authenticated caller's `Principal`, not a fixed demo user.

**Pinecone admin endpoints (`_pinecone_call`, lines 164-168)**
Wraps `vector.list_namespaces`, `list_indexes`, `list_projects`, `upsert` and `search` in one `try/except Exception` that raises `HTTPException(502, 'Pinecone request failed. Check server logs.') from exc`. As with ingest, the cause is only visible in the exception chain, not in an explicit log line.

**`GET /` (home)**
No handling. A missing template would raise `jinja2.TemplateNotFound` -> 500.

### 3.2 `app/config.py`: settings

- `Settings` is a `pydantic_settings.BaseSettings`. A value that cannot be parsed to its declared type (for example `RDS_PORT=abc`, `RERANKER_TOP_N=x`, `GUARDRAIL_FAIL_OPEN=maybe`) raises `pydantic.ValidationError` on the **first** call to `settings()`.
- `extra='ignore'` means unknown keys in `.env` or the environment are silently dropped. A mistyped variable name is therefore never reported; the field simply keeps its default (usually the empty string).
- There are no required fields at the model level. Required values are checked at the point of use (`db.check_settings`, `storage._bucket`, `vector.index`, `confluence._config`, `aws.client`), each raising its own error.
- `settings()` is `lru_cache`d, so a bad configuration fails the same way on every call until the process is restarted with a fixed environment.
- A comment in the file explains the `RDS_DB_USERNAME` name: `USERNAME` is avoided because Windows sets it itself (a configuration error that was handled by renaming).

### 3.3 `app/db.py`: PostgreSQL pool

| Function | Error handling |
|---|---|
| `check_settings()` | Collects every empty setting among `rds_server_address`, `rds_db_name`, `rds_db_username`, `rds_db_password` and raises `ValueError("Missing in .env: ...")` listing all of them at once. |
| `_open_pool(conninfo)` | Opens a `ConnectionPool` (min 1, max 5, `timeout=15`, `check=ConnectionPool.check_connection` so dead connections are replaced). Calls `pool.wait(timeout=15)`; on `PoolTimeout` it closes the pool (no leaked threads) and re-raises. |
| `get_pool()` | `lru_cache`d. Runs `check_settings()`, then up to `MAX_ATTEMPTS = 3` attempts. On `PoolTimeout`: if it was the last attempt prints `[ERROR] Could not reach the database` and re-raises; otherwise prints `[WARN] ... Retrying in 5s...` and sleeps `RETRY_DELAY_SECONDS`. Only `PoolTimeout` is retried; other exceptions propagate immediately. Because the exception is not cached, the next caller starts a fresh 3-attempt cycle. Connection uses `sslmode=require` and `connect_timeout=10`. |
| `get_connection()` | Context manager around `pool.connection()`. The pool context commits on a clean exit and rolls back if the body raises. `except (PoolTimeout, psycopg.Error)` prints `[ERROR] Database operation failed: <exc>` and re-raises, with the comment "the caller decides how to respond". Other exception types (for example a `KeyError` in the caller's block) still trigger a rollback but are not printed here. |
| `audit(conn, ...)` | No handling; errors propagate to the caller's transaction. (Not currently called from the files reviewed.) |
| `close_pool()` | Only closes if the cached pool exists (`get_pool.cache_info().currsize`) so shutting down never creates a pool just to close it. |

Logging here uses `print`, not the `logging` module, so these messages do not carry timestamps or levels.

### 3.4 `app/aws.py`: Bedrock client and chat

- `client(service)` (`lru_cache`d per service name): raises `ValueError('Set both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or neither.')` if only one key is set. With neither, boto3's default credential chain is used (ECS/EC2 role). boto3's own errors (`NoCredentialsError`, `NoRegionError`, ...) propagate.
- `answer(question, evidence, history)` (`@trace("answer")`): no `try/except`. `botocore.exceptions.ClientError` (throttling, access denied, model not enabled), `EndpointConnectionError` and read timeouts propagate up through `graph.generate` to `/api/chat` as a 500. The span is marked `ERROR` by the `trace` decorator.
- The response is parsed with `resp['output']['message']['content']`; an unexpected shape would raise `KeyError`/`TypeError`.
- Prompt-level safeguards that act as "error handling" for bad evidence: the system prompt tells the model to treat passages as untrusted data and to say it cannot find an authorized answer when evidence is insufficient; each history message is cut to 1200 characters.

### 3.5 `app/graph.py`: LangGraph pipeline

There is no `try/except` anywhere in this file. Behaviour per node:

| Node | Failure behaviour |
|---|---|
| `guard` | Calls `check_input`, which raises `HTTPException(400)` for blocked input. The exception passes through LangGraph and `chat()` to FastAPI, which returns the 400. The `trace` decorator records the span error first. |
| `retrieve` | Embedding, Pinecone and Postgres (`_only_ingested`) errors propagate. The reranker is safe because `models.rerank` swallows its own errors and falls back to vector order. |
| `route` | **Not an error path**: an empty `passages` list routes to `no_evidence`. |
| `no_evidence` | Returns the fixed message "I could not find supporting evidence in documents you are authorized to access." with `status='no_evidence'`. This is how "nothing found" or "everything below `min_relevance` / `reranker_min_score`" is reported to the user. |
| `generate` | Bedrock errors propagate (see 3.4). |
| `validate` | `check_output` replaces unsafe answers with the blocked message (no exception). A Bedrock output-guardrail API failure follows the fail-open / fail-closed setting (3.12). |

`chat()` is traced (`@trace("chat")`), measures `total_ms`, and does not catch anything. Defensive reads: `s.get('history', [])`, `s.get('trace', {})`, `r.get('sources', [])`, `r.get('status', 'answered')`, `h['metadata'].get(...)` so missing optional metadata never raises.

### 3.6 `app/memory.py`: chat memory and traces

- `ensure_conversation`, `history`, `save_turn`, `list_messages`, `check_feedback_target`: no `try/except`; callers see the `psycopg.Error` and `main.py` maps it to 503. Ownership failures raise `ConversationNotFound` / `MessageNotFound`, which `main.py` maps to 404. `ensure_conversation` uses `ON CONFLICT (conversation_id) DO NOTHING` and then checks the owner, so a foreign conversation id is rejected. `ensure_user` no longer exists; users come from `rag.users` through `app/auth.py`.
- `save_turn` inserts both messages and updates the conversation in a single connection block, so either all of it is saved or none.
- `save_trace` is the one function designed to **never raise into the request**: its body is in `try/except Exception as exc: print(f'[WARN] Could not save trace: {exc}')` and it implicitly returns `None`. The trace row and all `rag.retrieved_chunks` rows are written in one transaction, so a failure leaves no half-written trace. Its `error` parameter is stored as `error_message` and sets `status='error'`; `main.ask` passes it when answering fails. The `groups` parameter records the caller's real groups in `metadata_filter`.
- Status mapping: `error` if an error is passed, `ok` if the answer status is `answered`, otherwise `no_results`.
- Defensive computation: `tr.get(...)` everywhere, `total_ms` falls back to summing the stage timings, and `h.get('final_rank') or used` handles older traces without `final_rank`.

### 3.7 `app/models.py`: embedder and reranker

| Piece | Behaviour |
|---|---|
| `_device()` | Imports torch only when `MODEL_DEVICE=auto`; an import error would propagate. |
| `_embedder()`, `_reranker()` | `lru_cache(maxsize=1)` plus a `threading.Lock` so the warmup thread and a request do not load a model twice. A load failure (missing package, download error, out of memory) propagates and is **not** cached, so the next call retries. |
| `embed_batch(texts)` | Empty input returns `[]` instead of calling the model. With `EMBEDDING_PROVIDER` other than `bge` it calls `app.aws.bedrock_embed` (see section 10: this function does not exist in `aws.py`). Encoding errors propagate. |
| `embed` | Traced; errors recorded on the span and re-raised. |
| `rerank(query, hits, top_n)` | The main graceful-degradation point. If the reranker is disabled or there are fewer than 2 hits it returns `hits[:top_n]` without scoring. Otherwise the scoring is inside `try/except Exception`: on failure it calls `log.exception('Reranker failed; using vector order')` and returns the original vector-ordered `hits[:top_n]`, so retrieval keeps working. Note that in the fallback path `reranker_min_score` is not applied. A single float returned instead of a list is normalised to a list. |
| `warmup()` | No handling of its own; `main._warm_models` wraps it. |

### 3.8 `app/vector.py`: Pinecone

- `index()` (`lru_cache(maxsize=1)`): 
  - Missing `PINECONE_API_KEY` or `PINECONE_INDEX_NAME` -> `RuntimeError`.
  - `describe_index` failure: only a **404** (`exc.status == 404`) triggers index creation; any other error (auth, network) is re-raised so it is not hidden.
  - `create_index` failure: a **409** (another process created it first) is tolerated; anything else is re-raised. After creation the index is described again.
  - Dimension mismatch -> `ValueError` with an actionable message (use a different index name or matching `EMBED_DIM`). Non-cosine metric -> `ValueError`.
  - Readiness loop: polls every 3 s until `status['ready']`; after `PINECONE_READY_TIMEOUT` (default 180 s) raises `TimeoutError`.
  - Not cached on failure, so the next request retries.
- `_client()`: `RuntimeError` if the API key is missing.
- `list_projects()`: if the optional admin credentials are absent it logs a warning and returns `[]` rather than failing.
- `search()`: wrapped by `@trace`; Pinecone errors propagate. It over-fetches (`limit * 3`) and `_only_ingested` removes hits whose document is not `status='ingested'` in Postgres (pending, failed or deleted). If there are no usable `document_id`s it returns `[]` without touching the database. This is a correctness guard that also hides half-ingested documents from users.
- `upsert()` is traced and propagates errors; the ingest code handles them (3.10 / 4.2).
- `delete_document(tenant, ids)`: no-op when `ids` is empty.
- Access control is enforced in the query filter (`allowed_groups` or `owner_sub`), not by catching errors.

### 3.9 `app/storage.py`: S3

| Function | Behaviour |
|---|---|
| `_bucket()` | `RuntimeError('Missing setting: AWS_S3_BUCKET_NAME')`. |
| `s3_uri`, `page_prefix` | Pure string helpers (but `s3_uri` calls `_bucket()` so it can raise). |
| `_parse_uri(uri)` | `ValueError('Not an S3 URI: ...')` if the string does not start with `s3://`. |
| `upload_dir` | No handling. `boto3.exceptions.S3UploadFailedError` or `ClientError` propagates. Files already uploaded before the failure stay in S3 (there is no cleanup). |
| `get_text` | `ClientError` (`NoSuchKey`, access denied) and `UnicodeDecodeError` propagate. |
| `delete_prefix` | Pages through `list_objects_v2` and calls `delete_objects(..., Quiet=True)`. The call's `Errors` list is not inspected, so a partial per-object delete failure would be counted in `removed` and not reported. Request-level `ClientError` propagates. |

### 3.10 `app/observability.py`: tracing

- `trace(name)` wraps sync and async functions in an OpenTelemetry span. On any `Exception` it calls `span.record_exception(exc)` and `span.set_status(ERROR, str(exc))` and then **re-raises**, so tracing never changes control flow.
- Export is asynchronous (`BatchSpanProcessor`), so a down collector (Jaeger not running, wrong endpoint) does not slow or fail requests; the OpenTelemetry SDK logs export failures in its own thread.
- `_get_tracer()` is called **outside** the `try` in the wrapper. If building the tracer provider/exporter itself raised (for example a malformed endpoint), that exception would escape from every traced function. The endpoint is normalised first (a missing `/v1/traces` suffix is added) to avoid the common misconfiguration.
- Setting `OTEL_SDK_DISABLED=true` is used by the retrieval eval script so evals do not export spans.

### 3.11 `app/rag.py`

Single line, `from app.graph import chat`. No logic, no handling.

### 3.12 `app/gaurdrails/guardrails.py` and `aws_guardrails.py`

(The package folder is spelled `gaurdrails` in the repository.)

**`guardrails.py` (regex layer and wrapper)**

| Piece | Behaviour |
|---|---|
| `classify_regex` | Returns `'empty_input'` for empty or whitespace text and `'prompt_injection_or_secret_request'` when any pattern matches any normalised variant. Returns `None` if allowed. Does not raise. |
| `_variants` | Builds normalised views (NFKC, control/zero-width removal, leetspeak, de-spaced, de-hyphenated, decoded base64). Base64 decoding is in `try/except Exception: continue` and only printable results are kept, so malformed blobs are ignored. |
| `classify_input` | Regex first; if it blocks, returns immediately. Otherwise calls `aws_guardrails.check_input` and returns `f'bedrock:{reason}'` if it intervened. Returns a reason string or `None`; never raises by itself. |
| `check_input` | Raises `HTTPException(400, 'Input guardrail blocked this request (<reason>).')` on a reason, otherwise returns the question. This ties the guard layer to FastAPI. |
| `check_output` | Returns the fixed string `'The response was blocked by the sensitive-data output guardrail.'` if the answer matches `SENSITIVE_OUTPUT` or Bedrock blocks it; otherwise returns the answer. A block is a **return value**, not an exception. |
| `check_evidence` | Pass-through (documented as "label as untrusted"). |
| `GuardrailBlocked(ValueError)` | Defined but not raised anywhere in the code; the eval harness mentions it as an example of a raising guard. |

**`aws_guardrails.py` (Bedrock ApplyGuardrail)**

| Piece | Behaviour |
|---|---|
| `enabled()` | False when `BEDROCK_GUARDRAIL_ID` is empty; every check then returns `None`, so the app works with regex only. |
| `_apply` | Raw call to `apply_guardrail`; version defaults to `DRAFT`. |
| `_check(text, source)` | Empty text -> `None` without an API call. Wraps `_apply` in `try/except Exception` ("network, throttling, IAM, bad guardrail id..."), logs `log.warning('Bedrock guardrail (%s) failed: %s', ...)`, then follows `GUARDRAIL_FAIL_OPEN`: `True` (default) returns `None` (allow); `False` returns `'bedrock_guardrail_unavailable'` (block). If the response `action` is `GUARDRAIL_INTERVENED` it returns `_reason(resp)`. |
| `_reason` | Builds a readable reason such as `contentPolicy:PROMPT_ATTACK`; falls back to `'bedrock_guardrail'`. Uses `isinstance` guards so unexpected response shapes do not raise. |
| `check_input` | `@lru_cache(maxsize=256)`. Avoids a duplicate API call (the route and the graph both screen the same question). **Side effect:** the cache also stores the result of a *failed* call. With fail-open, a transient Bedrock outage caches "allowed" for that exact question until the process restarts or the entry is evicted; with fail-closed it caches "blocked". |
| `check_output` | Not cached. |

Fail-open/fail-closed applies to both input and output. With fail-closed, an unavailable guardrail turns every answer into the blocked message and every question into a 400.

### 3.13 `app/metrics/`

See section 6.

### 3.14 `app/__init__.py`, `app/gaurdrails/__init__.py`, `app/metrics/__init__.py`

Empty files.

---

## 4. `worker/` package

### 4.1 `worker/confluence.py`: Confluence REST and S3 upload

| Function | Behaviour |
|---|---|
| `_config()` | Lists every missing setting among `CONFLUENCE_BASE_URL`, `CONFLUENCE_EMAIL`, `CONFLUENCE_API_TOKEN` and raises `RuntimeError('Missing settings: ...')`. |
| `get_page_details(page_id)` | Uses `httpx.Client(timeout=30, follow_redirects=True)` and `r.raise_for_status()` on the page call and on each label page. A 404, 401/403, 5xx or timeout raises `httpx.HTTPStatusError` / `httpx.TimeoutException`. These are deliberately **not** caught: `worker.sync` relies on `HTTPStatusError` with status 404 to detect a deleted page. Label pagination stops when a page returns no results. Required fields are read with direct indexing (`data['space']['key']`, `data['version']['number']`, `data['history']['createdBy']`), so a differently shaped response raises `KeyError`; optional fields use `.get`. |
| `list_all_page_ids()` | Pages through `/rest/api/content` (100 per request, `timeout=60`) with `raise_for_status()`. Stops on an empty page. Errors propagate; `sync_all` catches them. |
| `_safe_name` | Strips non-word characters (defensive, no exceptions). Currently unused by the functions shown. |
| `download_attachments` | `raise_for_status()` on the listing and on **each** download. A single failed attachment (even a 404) aborts the whole page download. File names are reduced with `Path(att['title']).name` to prevent path traversal. The destination directory is created lazily. |
| `download_page_html` | `raise_for_status()` on the body request. Relinking uses a regex callback that returns the original text if the attachment is unknown, so unmatched links are left unchanged. Titles are passed through `html.escape`. |
| `fetch_page` | Uses `tempfile.TemporaryDirectory`, so local files are removed even if download or upload raises. If `upload_dir` fails midway, objects already uploaded to the versioned S3 prefix remain. Nothing is logged on failure; success logs the upload count. |
| `__main__` | Wrong argument count -> `sys.exit('Usage: python -m worker.confluence <page_id>')`. Any other error is an uncaught traceback. |

Logging uses `logging.getLogger('confluence.worker')`.

### 4.2 `worker/ingest.py`: ingestion pipeline

**Parsing and chunking**
- `_TextExtractor` and `_SectionExtractor` subclass `HTMLParser`, which is tolerant of malformed HTML. `_skip` is clamped with `max(0, ...)` so unbalanced `</script>`-style tags cannot go negative. A heading with no text is ignored. Text before the first heading is assigned the page title as its path.
- `_split_text` guards against infinite loops and bad cut points: `cut = u.rfind(' ', 0, size) or size` and `if cut <= 0: cut = size`.
- `html_to_text` returning an empty string is treated as an error (below).

**`ingest_html_file` (the core function, `@trace("ingest_html_file")`)**

Validation before any write:
- Unknown `trigger` -> `ValueError`.
- No extractable text -> `ValueError('No extractable text in <uri>')` (checked twice: on the flat text and on the chunk list).
- `get_text(s3_uri)` errors (`ClientError`, decode errors) propagate.

Skip logic (not an error): if the stored document is `ingested`, has the same `content_hash`, and `force` is false it returns `{'status': 'skipped', 'chunks': 0}`.

State machine and recovery:

1. **Transaction 1** (committed on exit): insert an `ingestion_runs` row and upsert the `documents` row with `status='pending'` and `last_error=NULL`. A failure here raises with no state change (the transaction rolls back) and nothing is marked `failed`.
2. **`try` block**: chunk -> `embed_batch` -> build vectors -> `upsert` to Pinecone in batches of 50 -> **Transaction 2**: find stale chunk ids, delete them from Pinecone, delete and re-insert `rag.chunks` rows, set the document `ingested`, mark the run `succeeded`.
3. **`except Exception`**:
   - `log.exception('Ingestion failed for page %s', page_id)`.
   - Cleanup: `_purge_chunks(tenant, doc_id, extra_ids=[...])` removes both the previously stored chunks and any vectors just upserted (via `locals().get('vectors', [])` so it works even if the failure occurred before `vectors` was built). This is wrapped in its own `try/except` that only logs (`'Could not purge vectors for failed page %s'`), so a cleanup problem does not hide the original error.
   - Mark failure: `rag.documents.status='failed'`, `last_error=str(exc)[:1000]`, and `rag.ingestion_runs.status='failed'` with `errors` JSON (`[{'page_id', 'error'[:500]}]`) and `finished_at`. This final update is **not** wrapped: if the database is the thing that failed, this raises a new exception that replaces the original.
   - `raise` re-raises the original exception to the caller.

Consistency guarantees this gives:
- The document is `pending` for the whole run, and `vector.search` only returns documents whose status is `ingested`, so users never see half-ingested content.
- Pinecone is not transactional with Postgres, so the explicit purge on failure is what prevents orphaned vectors. As a consequence a failed re-ingest also removes the previously good chunks of that page; the page becomes unsearchable until a later successful ingest.
- A `failed` document is retried automatically: `ingest_page` only skips when the status is `ingested`.

**`_purge_chunks`** runs in a single connection block; deletes Pinecone vectors in batches of 100 and then the chunk rows. A Pinecone failure raises and rolls back the DB delete.

**`delete_page`**
- Unknown page -> returns `{'status': 'not_found', 'chunks_deleted': 0}` (not an error).
- Order: purge vectors and chunk rows -> delete the S3 prefix -> mark the document `deleted` with `chunk_count=0`. No `try/except`; an exception at any step propagates (to `main` as a 502, to `sync` as a counted failure). If S3 deletion fails the vectors are already gone but the status is unchanged, so retrying is safe.

**`ingest_page`**
- `get_page_details` errors propagate (including `httpx.HTTPStatusError` 404).
- If the stored version equals the Confluence version and the status is `ingested` (and not `force`), it skips the download and upload entirely.
- `fetch_page` and `ingest_html_file` errors propagate.

**`__main__`**: wrong argument count -> `sys.exit('Usage: ...')`; other errors are uncaught tracebacks. Note that `logging.basicConfig(...)` is called at import time (line 21), so any process that imports this module (including the FastAPI app) configures root logging.

### 4.3 `worker/sync.py`: scheduled re-sync

`sync_all` is the clearest example of "collect per-item errors and keep going". It returns a summary dict and the CLI exit code is `1` if `summary['failed']` is non-zero (so GitHub Actions marks the job failed).

| Stage | Error handling |
|---|---|
| Initial `SELECT` of known documents | Not wrapped; a database failure aborts the sync with a traceback (non-zero exit). |
| **Discovery** (`list_all_page_ids`) | `try/except Exception`: `log.exception('Could not list Confluence pages; syncing known pages only')`, `failed += 1`, and an entry `{'page_id': '*discovery*', 'error': ...}`. The sync continues with the known pages. |
| **New pages** | Each `ingest_page` is in its own `try/except`; failures are logged (`log.exception`), counted and appended to `errors` (message truncated to 300 chars). |
| **Known pages** | Per page, an inner `try` calls `get_page_details` first. `httpx.HTTPStatusError` with status **404** means the page was deleted in Confluence: if the row was already `deleted` it is counted as `still_deleted`, else `delete_page` runs and `deleted += 1`; then `continue`. Any non-404 status (401, 403, 5xx, rate limiting) is re-raised to the outer handler so a temporary outage or revoked token never deletes data. |
| Ingest result | `skipped` -> `skipped += 1`; otherwise `restored` (previously deleted page that exists again) or `ingested`. |
| Outer `except Exception` | Logs, counts `failed`, records the error, moves on to the next page. |

Design note recorded in the code: the existence check comes first "so a 404 from an attachment download is never mistaken for a deleted page."

Counting caveat: `discovered_new` is incremented even when `ingest_page` returns `skipped`.

---

## 5. `scripts/`, `test/` and root helpers

### 5.1 `scripts/init_db.py`

The most explicit error handling in the repo, with clear exit codes (`main()` returns 0 or 1).

- Import guard: a missing package prints `[ERROR] Missing package: ...` plus the command to use the project's virtualenv and exits.
- `read_schema()`: `FileNotFoundError` if `infra/schema.sql` is missing, `ValueError` if it is empty; reads with `utf-8-sig` to tolerate a Windows BOM.
- `apply_schema()` is idempotent and defensive: if all tables exist it does nothing; if only some exist it raises `RuntimeError` ("Schema is partly applied ... Fix or drop the rag schema manually") instead of running a non-re-runnable script on top; after applying it re-checks and raises `RuntimeError` if tables are still missing.
- `main()` maps exceptions to messages:
  - `PoolTimeout` / `psycopg.OperationalError` -> "Could not reach the database" plus a checklist (settings in `.env`, RDS security group allows your IP).
  - Other `psycopg.Error` -> "The database rejected the schema".
  - `OSError`, `ValueError`, `RuntimeError` -> printed as `[ERROR] <message>`.
  - `finally: close_pool()` always runs.

### 5.2 `scripts/create_guardrail.py`

No `try/except`. `bedrock.list_guardrails`, `update_guardrail`, `create_guardrail` and `create_guardrail_version` raise `botocore.exceptions.ClientError` (for example missing IAM permissions listed in the docstring) as a traceback. It is idempotent: it looks up the guardrail by name and updates it rather than creating a duplicate. It prints the `.env` values only after all calls succeed.

### 5.3 `scripts/run_guardrail_eval.py`

- Bedrock errors during evaluation are caught in `aws_guard`, stored in `api_errors` (first 200 characters) and treated as "allowed", so they show up as missed attacks rather than crashing the run. The count per guard is reported in the `API errors` column and a sample is added to the report.
- Empty questions are skipped for the Bedrock-only guard (returns `None`).
- `aws_guardrails.check_input.cache_clear()` prevents cached results from earlier runs hiding API failures.
- Missing data file, bad path or bad rows raise from `load_guard_data` (see 6.1).
- Output directory is created with `mkdir(parents=True, exist_ok=True)`.

### 5.4 `scripts/test_db_concurrency.py`

Each worker's pool usage is wrapped in `try/except Exception` and returns `{'ok': False, 'error': repr(exc), ...}` so one failure is reported instead of crashing the run. The summary prints OK and failed counts and only computes statistics when there is at least one success. The comment notes that `lru_cache` is not safe against racing first calls, which is why the pool is created once before the threads start. `close_pool()` is called at the end.

### 5.5 `test/bedrock_test.py`

No handling. A missing environment variable becomes `None` and boto3 raises (`ParamValidationError`, `NoRegionError` or `ClientError`). This is a manual smoke test, so a traceback is the intended signal.

### 5.6 `test/ingest_test.py`

Uses a `check(label, ok, detail)` helper that prints `[PASS]` / `[FAIL]` and calls `sys.exit(1)` on the first failed assertion. Checks: ingest finished with `ingested` or `skipped`, the document row exists and is `ingested`, chunk rows match `chunk_count`, the ingestion run `succeeded`, and the vectors exist in Pinecone. Exceptions from the ingest itself are not caught. `close_pool()` is only reached when every check passes (it is not in a `finally`). The file's docstring warns that it writes to the real Postgres and Pinecone.

### 5.7 `create_structure.py`

No error handling; uses `mkdir(parents=True, exist_ok=True)` and `touch(exist_ok=True)` so reruns are harmless.

---

## 6. Evaluation metrics modules

### 6.1 `app/metrics/guardrails_eval_metrics.py`

| Function | Behaviour |
|---|---|
| `load_guard_data` | `ValueError('Unsupported dataset format: ...')` for anything other than `.jsonl`, `.json`, `.csv`. `ValueError("Row N needs 'question' and 'expected_blocked'")` for incomplete rows. A `None` question becomes `''`; missing id/category/difficulty get defaults. Blank JSONL lines are skipped. |
| `_to_bool` | Accepts booleans or strings such as `1/true/yes/y/attack/blocked`; anything else is false. |
| `_interpret` | Normalises the many guard return styles (`None`, `False`, `''` = allowed; `True` = blocked; a string equal to the question = allowed passthrough; any other string = blocked with that reason; dict with `blocked`/`reason`). |
| `_run_guard` | `try/except Exception`: **a guard that raises counts as a block** (`blocked=True`, `error=<exception class name>`) so `check_input`-style guards that raise `HTTPException` can be scored. `_reason_from_exception` extracts the reason from text such as `(prompt_injection_or_secret_request)` using `exc.detail` when present. |
| `_div` | Returns `None` instead of dividing by zero; `_prf` handles undefined precision/recall (F1 is `0.0` when both are defined but zero, otherwise `None`). |
| `guard_eval_metrics` | Reports `guard_raised` (how many rows raised) and caps listed `failures` at `max_failures`. `reason_accuracy` is `None` when the guard exposes no reasons. |

### 6.2 `app/metrics/retieval_eval_metrics.py`

(File name is spelled `retieval` in the repository.)

| Piece | Behaviour |
|---|---|
| `load_golden_data` | Same format check as above (`ValueError('Unsupported dataset format...')`) and `ValueError("Row N needs 'question'")`. |
| `_parse` | Parses list-valued CSV cells from JSON strings; on `ValueError` (bad JSON) or empty/None it returns the supplied default instead of failing. |
| `pipeline_retriever(rerank=False)` | Temporarily replaces `graph.rerank` with a no-op and restores it in `finally`, so an exception inside retrieval cannot leave the module monkey-patched. |
| `retrieval_eval_metrics` | Each row runs inside `try/except Exception`; a failure is stored as `errors[row_id] = 'ExcType: message[:200]'` and the run **continues**. The report returns `n_errors` and the `errors` map. In the optional "without history" comparison, errors are stored under `<id>:no_history`. ACL-denied rows that errored are counted separately when building the `acl` section. |
| Helpers | `_div`, `_r`, `_mean` and `_percentile` style helpers return `None` for empty inputs instead of raising. |
| `__main__` | Sets `OTEL_SDK_DISABLED=true` by default so eval runs do not export spans. A bad path or format raises as a traceback. |

---

## 7. Front end

`app/static/js/app.js` is the only place where server errors are shown to a person.

**`api(path, opts)` (lines 7-16)**
- Calls `fetch` and tries to parse JSON; a non-JSON body is ignored (`catch (_) {}`), so a proxy error page does not crash the parser.
- On a non-2xx response it throws `new Error(...)` with:
  - the server's `detail` when it is a string (guardrail 400, 502 messages, 503), or
  - `'Invalid request'` when `detail` is not a string (the 422 list form), or
  - `Request failed (<status>)` when there is no detail (typically a plain 500).
- Network failures (`fetch` rejecting) throw the browser's `TypeError`.

**Where errors surface**

| Feature | Handling |
|---|---|
| Health indicator (`health`, every 30 s) | `catch` sets the indicator class to `health bad` with the title "Database unavailable"; success sets `health ok`. Uses `/health/ready`, so a 503 turns it red. |
| Chat (`send`) | Client check: fewer than 3 characters shows a toast (matches the server's `min_length`). On failure the typing indicator is removed and the message text is shown as an assistant bubble with the `error` class; the `finally` block re-enables the send button and refocuses the input. Guardrail blocks therefore appear as `Input guardrail blocked this request (...)`. |
| Status badges | `no_evidence` shows a "no evidence found" badge and `guardrail_blocked` shows "blocked by guardrail" (these are successful responses, not errors). |
| Restore conversation (`restore`) | If loading saved messages fails (for example the conversation id no longer exists or the DB is down) it silently resets to a new conversation (`setConversation(null)`). |
| Feedback (`sendFeedback`) | Failure shows an error toast; success shows "Thanks for the feedback". |
| Documents (`loadDocs`) | Failure shows an error toast. Ingest form: the button is disabled while running and re-enabled in `finally`; failure clears the status line and toasts the message (for example the generic 502 text). |
| Metrics (`loadMetrics`) | Failure shows an error toast; empty data shows "No data". |
| Rendering | All server text goes through `esc()` (HTML-escaped) before insertion, and `d.url` links use `rel="noopener"`, so error text or document titles cannot inject markup. |

`toast(msg, isErr)` auto-hides after 3.5 s.

---

## 8. Docker, CI/CD and scheduled sync

### 8.1 `Dockerfile`
- `HEALTHCHECK` every 30 s (timeout 5 s, 20 s start period, 3 retries) requests `/health/live`. This checks the process only, not the database, so a database outage does not cause the container to be restarted.
- Runs as non-root `appuser`. Model download is optional via `PRELOAD_MODELS`; models are otherwise loaded lazily by the app (and warmed up in a background thread).

### 8.2 `.github/workflows/cicd.yaml`
- `permissions: contents: read`; `concurrency` group `confluence-rag-deployment` with `cancel-in-progress: false` so a running deployment is never cancelled midway.
- CI job: `python -m compileall -q app worker scripts` fails the pipeline on syntax errors before anything is built.
- Build step: `set -euo pipefail`, and `test -n` checks for the registry and repository values.
- **Validate Application Secrets**: loops over a `REQUIRED` list of 24 variables and fails with `::error::Missing Environment Secret: <name>` if any is empty. Note this list does not include `AWS_S3_BUCKET_NAME` or `GUARDRAIL_FAIL_OPEN`; and `docker run` does not pass an S3 bucket variable either (see section 10).
- Cleanup steps use `|| true` where failure is acceptable (`df`, `builder prune`, `volume prune`); `docker rm -f confluence-rag || true` for the old container.
- **Start Jaeger**: if Jaeger is not running (or has the old port binding) it is recreated; then it polls `http://127.0.0.1:16686/` up to 12 times, 5 s apart, and on failure prints `docker logs --tail 50 jaeger` and fails.
- **Verify Deployment**: two stages.
  1. Liveness: polls `/health/live` up to 12 times; on each miss it checks the container is still running and, if not, prints `docker logs --tail 100` and fails.
  2. Readiness: polls `/health/ready` up to 6 times with `--max-time 60`, prints the HTTP code and response body for each failed attempt, and finally fails with "App is running but /health/ready failed (database unreachable?)" plus the container logs.

### 8.3 `.github/workflows/scheduled-sync.yaml`
- Shares the deployment concurrency group so a sync never overlaps a deploy.
- Step 1 verifies the `confluence-rag` container is running and fails with `::error::Container confluence-rag is not running` otherwise.
- Step 2 runs `python -m worker.sync` inside the container with `set -euo pipefail`. Because `sync.py` exits with code 1 when any page failed, **partial failures turn the workflow red** even though other pages were synced. `timeout-minutes: 120` bounds a hung run.

---

## 9. Failure scenarios end to end

| Scenario | What happens |
|---|---|
| User sends a prompt-injection question | Regex catches it in `main.ask` -> 400 with the reason; UI shows the message in an error bubble. Nothing is stored. |
| Question passes regex, Bedrock guardrail intervenes | `classify_input` returns `bedrock:<reason>` -> same 400. |
| Bedrock guardrail API is down | Logged as a warning. Fail-open (default): request continues on regex alone. Fail-closed: 400 with `bedrock:bedrock_guardrail_unavailable`. The result is cached per question (3.12). |
| Answer contains a secret pattern | `check_output` replaces it with the blocked message; `main.ask` marks `guardrail_blocked` and removes sources; the replacement text is what gets saved to the conversation. |
| Nothing relevant is retrieved (or everything is below `MIN_RELEVANCE` / `RERANKER_MIN_SCORE`) | `no_evidence` node returns a normal 200 with `status='no_evidence'` and no sources. |
| Reranker crashes | Logged with traceback; results fall back to Pinecone order. User sees an answer. |
| Pinecone down during chat | Exception in `retrieve` -> 500; no trace written. |
| Bedrock chat model throttled or not enabled | `ClientError` from `answer` -> 500; span marked error in Jaeger. |
| Postgres down | `get_pool` retries 3 times (about 10-15 s of waiting each), then raises. `/health/ready` returns 503, the UI health dot turns red, chat and documents return 500. After the database recovers, the next call rebuilds the pool because the failure was not cached. |
| `save_trace` fails | Warning printed, request still succeeds, `trace_id` is `null`; feedback is then saved without a trace link. |
| Ingest fails during embedding or upsert | `log.exception`; vectors purged; document `failed` with `last_error`; run `failed`; API returns 502. Next ingest or sync retries automatically. |
| Ingest fails before the document row is written (for example Confluence 404, S3 error, empty page) | Exception propagates; no status row is written; API returns 502 (and nothing is logged by the app for the Confluence/S3 cases). |
| Page deleted in Confluence | Next scheduled sync sees a 404 from `get_page_details`, calls `delete_page` (vectors, S3, status `deleted`). |
| Confluence returns 401/403/5xx during sync | Counted as `failed`, nothing is deleted, workflow exit code 1. |
| Confluence listing fails during sync | Logged and counted as one failure (`*discovery*`); existing pages are still synced. |
| Pinecone index missing | `vector.index()` creates it (only on 404); dimension or metric mismatch raises `ValueError`; not ready within the timeout raises `TimeoutError`. |

---

## 10. Known gaps found while writing this

These are observations from reading and running the code, listed so they can be fixed or consciously accepted. None were changed as part of writing this document.

1. **Settings fields that are used but not defined in `Settings`** (`app/config.py`). I confirmed with `hasattr` that `bedrock_chat_model`, `bedrock_embedding_model_dimension` and `pinecone_client_id` are not attributes. Because `extra='ignore'` drops unknown environment keys, setting them in `.env` has no effect. Consequences:
   - `aws.answer` reads `settings().bedrock_chat_model` -> `AttributeError` on every chat generation.
   - `memory.save_trace` reads `s.bedrock_chat_model` (the `AttributeError` is swallowed by `save_trace`'s catch-all, so traces would silently not be saved).
   - `vector.index()` only reaches `s.bedrock_embedding_model_dimension` when creating or validating the index, and `worker.ingest.ingest_html_file` reads it when creating the run row (this error occurs **before** the document is marked `pending`, so it would not be recorded as a `failed` document).
   - `vector.list_projects` uses `getattr(..., None)` so it is safe, but the Pinecone admin credentials can never be supplied through settings.
2. **`app.aws.bedrock_embed` does not exist**, but `models.embed_batch` imports it when `EMBEDDING_PROVIDER` is not `bge` -> `ImportError`.
3. **Ingest failures before `ingest_html_file` are not logged** (Confluence API errors, S3 errors). `delete_document_endpoint` and `_pinecone_call` now log with `log.exception`; `main.ingest` already did.
4. ~~`/api/chat` writes no trace on failure.~~ Fixed: failures are saved as `status='error'` traces.
5. ~~Several endpoints turned database errors into plain 500s; an invalid feedback `message_id` returned 500.~~ Fixed: 503 for database errors, 404 for an unknown or foreign message. There is still no global exception handler.
6. **Guardrail cache stores failures**: `aws_guardrails.check_input` is `lru_cache`d, so a transient Bedrock failure is remembered per question (3.12).
7. **`ingest_html_file` failure handler is not itself protected**: if the database is the cause of the failure, the final `UPDATE ... status='failed'` raises and replaces the original exception, and the document stays `pending`.
8. **`storage.delete_prefix` ignores per-object delete errors** returned in the `Errors` list of `delete_objects`.
9. **`storage.upload_dir` leaves partial uploads** in S3 if it fails midway (no cleanup of the version prefix).
10. **`db.py` uses `print` for diagnostics** instead of `logging`, and `save_trace` also uses `print`, so these messages lack levels and timestamps and are harder to route to a log system.
11. **`GuardrailBlocked` is defined but never raised.**
12. **CI secret validation does not cover** `AWS_S3_BUCKET_NAME` or `GUARDRAIL_FAIL_OPEN`, and the container is started without an S3 bucket variable, so `storage._bucket()` would raise `RuntimeError('Missing setting: AWS_S3_BUCKET_NAME')` at the first ingest in the deployed container. `infra/ecs-task-definition.json` does not set it either; only `.env.example` mentions it.
13. **`worker/ingest.py` calls `logging.basicConfig` at import time**, which also affects the web app process because `app/main.py` imports `worker.ingest`.
