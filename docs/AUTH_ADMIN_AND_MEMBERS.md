# Authentication and authorization: one admin, many members

Status: **implemented.** The code is in `app/auth.py`, `app/main.py` and `app/memory.py`, the migration is in `infra/migrations/`, and the tests are in `test/test_auth.py`. See [Rollout](#16-rollout) for the steps to switch it on.

The system is for internal use by one organisation. There are no external users. Everyone who signs in sees the same Confluence content. The only differences between users are what they are allowed to *do*, and whose chat history they can *see*.

Contents

1. [Roles](#1-roles)
2. [Permission matrix](#2-permission-matrix)
3. [Token model](#3-token-model)
4. [Database changes](#4-database-changes)
5. [Request flow and enforcement](#5-request-flow-and-enforcement)
6. [Data isolation rules](#6-data-isolation-rules)
7. [Admin user management API](#7-admin-user-management-api)
8. [Error contract](#8-error-contract)
9. [Front end changes](#9-front-end-changes)
10. [Configuration](#10-configuration)
11. [Files that change](#11-files-that-change)
12. [Test plan](#12-test-plan)
13. [Security notes and limits](#13-security-notes-and-limits)
14. [Assumptions to confirm](#14-assumptions-to-confirm)
15. [Upgrade path to SSO](#15-upgrade-path-to-sso)
16. [Rollout](#16-rollout)

---

## 1. Roles

| Role | How many | Purpose |
|---|---|---|
| `admin` | Exactly one | Runs the system: loads and deletes documents, manages members, reads metrics. |
| `member` | Any number | Uses the assistant: chats, gives feedback, reads their own history. |

Both roles get `groups = ['workspace']`. The existing retrieval ACL in `app/vector.py` (`allowed_groups` or `owner_sub`) and the way ingestion tags chunks stay unchanged. The role never changes *which documents* a person can retrieve, only *which actions* they can take.

## 2. Permission matrix

| Endpoint | admin | member |
|---|---|---|
| `POST /api/chat` | yes | yes |
| `POST /api/feedback` (own messages only) | yes | yes |
| `GET /api/conversations/{id}/messages` | any conversation (read only) | own conversations only |
| `GET /api/me` (who am I; used by the UI) | yes | yes |
| `GET /api/documents` | yes | yes |
| `GET /api/admin/metrics` | yes | no (403) |
| `POST /api/documents/ingest` | yes | no (403) |
| `DELETE /api/documents/{page_id}` | yes | no (403) |
| `/api/pinecone/*` | yes | no (403) |
| `POST /api/admin/users` | yes | no (403) |
| `GET /api/admin/users` | yes | no (403) |
| `POST /api/admin/users/{user_id}/rotate-token` | yes | no (403) |
| `DELETE /api/admin/users/{user_id}` (disable) | yes | no (403) |
| `GET /`, `/health/live`, `/health/ready` | public | public |

Rules behind the table:

- Every route is protected unless it is listed as public. A route must opt out of auth explicitly.
- `/health/*` stays open for load balancer probes. `/` only serves the login UI.
- Metrics and traces contain every member's questions, so they are admin only.

## 3. Token model

Each person has a personal bearer token. The client sends `Authorization: Bearer <token>` on every API call.

| Property | Rule |
|---|---|
| Format | At least 32 random bytes from a CSPRNG, URL-safe encoded, with a short prefix such as `rag_` so leaked tokens are easy to spot in scans. |
| Shown | Once, when created or rotated. It cannot be read back afterwards. |
| Stored | Only the SHA-256 hash. The plain token is never written to the database, logs or traces. |
| Compared | Hash the presented token, look it up by hash, compare in constant time. |
| Lifetime | Optional `token_expires_at`. Null means no expiry. |
| Revocation | Disable the user or rotate the token. Takes effect on the next request. |

SHA-256 is acceptable here (rather than bcrypt or argon2) because the tokens are long random values, not human-chosen passwords, so there is nothing to brute-force or dictionary-attack.

### Admin bootstrap

The admin cannot be created through the API, because nobody is authorized yet to call it. Instead:

1. An operator generates an admin token offline and stores its SHA-256 hash in a secret (`ADMIN_TOKEN_HASH`).
2. On startup the app upserts the admin row (`external_id = 'admin'`, `role = 'admin'`) with that hash.
3. The database enforces a single admin with a unique partial index on `role = 'admin'`.

Rotating the admin token means changing the secret and restarting. Members are created and managed afterwards through the admin API (section 7).

## 4. Database changes

`rag.users` already has `user_id`, `external_id`, `email`, `display_name`, `preferences`, `created_at` and `last_seen_at`. The auth columns do not exist yet, so a migration is needed even though the table is currently empty. Being empty only makes it simpler: no backfill, and the new `NOT NULL` columns can be added without risk.

New columns on `rag.users`:

| Column | Type | Notes |
|---|---|---|
| `role` | `text NOT NULL DEFAULT 'member'` | `CHECK (role IN ('admin','member'))`. |
| `token_hash` | `text` | Unique. Indexed for the per-request lookup. Null means the user cannot sign in. |
| `is_active` | `boolean NOT NULL DEFAULT true` | Set to false to disable a user without deleting their history. |
| `token_expires_at` | `timestamptz` | Nullable. |
| `token_rotated_at` | `timestamptz` | Audit aid. |

New constraints and indexes:

```sql
CREATE UNIQUE INDEX users_token_hash_key ON users (token_hash) WHERE token_hash IS NOT NULL;
CREATE UNIQUE INDEX users_single_admin   ON users ((role)) WHERE role = 'admin';
```

Delivery, in two parts:

1. **`infra/schema.sql`**: add the columns, so fresh installs get them.
2. **A migration script** with `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` and `CREATE ... INDEX IF NOT EXISTS`, so it is safe to run more than once against the existing database. It ships with a rollback section.

Optionally, a small `rag.auth_events` table (user, event type, time, source IP) can record sign-in failures, token rotations and disable actions. This is not required for the first version.

## 5. Request flow and enforcement

```
request
  -> current_principal (dependency)
       read Authorization header            missing or not "Bearer x"  -> 401
       sha256(token)                        unknown hash               -> 401
       lookup user by token_hash            is_active = false          -> 401
                                            token_expires_at passed    -> 401
       update last_seen_at (throttled)
       build Principal(user_id, subject, role, groups, tenant)
  -> require_role("admin")  (only on admin routes)
                                            role mismatch              -> 403
  -> route handler uses principal for ACL and ownership checks
```

- `Principal` is built from the **database row**. Role and groups are never read from the request body or query string. This closes the current hole where `/api/pinecone/search` accepts `groups` from the caller.
- `last_seen_at` is updated at most once per minute per user, so authentication does not become a write on every request.
- Failed lookups are rate limited per client IP. 32 random bytes cannot realistically be guessed, but the limit keeps logs and the database quiet under abuse.
- 401 and 403 responses use one generic message each. They do not say whether a token was unknown, disabled or expired.

## 6. Data isolation rules

Both roles see the same documents, but conversations are private.

| Rule | Behaviour |
|---|---|
| Ownership | A conversation belongs to the user who created it. Every read and write checks `conversation.user_id`. |
| Foreign conversation | A member asking for, or posting into, another user's conversation gets **404**, not 403, so UUIDs cannot be probed. |
| New conversation id | A client-supplied `conversation_id` that does not exist is created for the caller. One that exists and belongs to someone else returns 404. |
| Admin access | The admin can **read** any conversation for support and debugging. The admin cannot **write** into another user's conversation. |
| Feedback | Accepted only for messages in the caller's own conversations. An unknown or foreign `message_id` returns 404. |
| Disabled members | Their history is kept. The admin can still read it. |
| Traces | `query_traces.user_id` records the real user. `metadata_filter` records the principal's real groups instead of the hard-coded `workspace`. |

In `app/memory.py`, `history()`, `list_messages()` and `ensure_conversation()` gain a `user_id` argument, and a failed ownership check raises a not-found error that `main.py` maps to 404.

## 7. Admin user management API

All routes require the admin role.

| Route | Body | Result |
|---|---|---|
| `POST /api/admin/users` | `external_id`, `display_name`, optional `email`, optional `expires_in_days` | Creates a member and returns the token **once**. 409 if `external_id` exists. |
| `GET /api/admin/users` | none | Lists users: id, external id, name, role, `is_active`, `last_seen_at`, `token_expires_at`. Never returns hashes. |
| `POST /api/admin/users/{user_id}/rotate-token` | none | Issues a new token, returned once. The old token stops working immediately. |
| `DELETE /api/admin/users/{user_id}` | none | Disables the user (`is_active = false`). Does not delete history. |

Guard rails:

- The admin cannot disable or demote themselves, and cannot create a second admin.
- Creating a member always assigns `role = 'member'`. The role is not a request field.

## 8. Error contract

| Status | When |
|---|---|
| 400 | Input guardrail blocked the question. |
| 401 | Missing, malformed, unknown, disabled or expired token. |
| 403 | Valid user, but the role is not allowed. |
| 404 | Conversation or message not found, or not owned by the caller. |
| 409 | Creating a member whose `external_id` already exists. |
| 422 | Request validation failed. |
| 429 | Too many failed sign-in attempts from one address. |
| 502 | Bedrock or Pinecone failed during chat. |
| 503 | Database unavailable. |

Responses never contain stack traces or vendor error text. The full exception goes to the server log, and for chat, into the saved trace with status `error`.

### Chat endpoint

`/api/chat` handles failures around the history and answer steps (implemented; see `docs/error_handling.md` 3.1):

- Wrap `chat()`: a Bedrock or Pinecone failure becomes 502 with a generic message.
- Wrap the database calls: a connection failure becomes 503.
- On failure, still call `save_trace(..., status='error', error=...)` so the failure is visible in metrics.
- The question and answer are saved only if the turn completes. A failed request leaves an empty conversation row (needed for the error trace) but no messages.

### Feedback endpoint

- Look up the message first and check ownership. Unknown or foreign `message_id` returns 404, not a raw foreign-key 500.
- Return 503 if the database is down.

## 9. Front end changes

`app/static/js/app.js` and `app/templates/index.html`:

- On first load, ask for the token. Keep it in `sessionStorage` (cleared when the tab closes), not `localStorage`.
- `api()` adds `Authorization: Bearer <token>` to every request.
- A 401 clears the stored token and shows the prompt again. A 403 shows a "not allowed" toast.
- The Documents-admin, Metrics and Users views are shown only to the admin. This is cosmetic. The API enforces access.
- An optional Users tab lets the admin create a member, shows the token once with a copy button, and offers rotate and disable. The same actions work with curl.
- The stored `conversation_id` in `localStorage` should be keyed by user, so two people on one browser do not reuse each other's conversation id.

## 10. Configuration

New settings in `app/config.py`, documented in `.env.example`:

| Setting | Default | Meaning |
|---|---|---|
| `app_env` | `prod` | `dev` or `prod`. |
| `auth_enabled` | `true` | Turning it off is allowed only when `app_env = dev`. The app refuses to start otherwise. |
| `admin_token_hash` | none | SHA-256 hash of the admin token. Required when auth is enabled. |
| `token_last_used_interval_seconds` | `60` | Throttle for `last_seen_at` writes. |
| `auth_fail_limit_per_minute` | `20` | Failed attempts allowed per client address. |

The admin token hash belongs in Secrets Manager or the ECS task secrets, not in the repository. `infra/ecs-task-definition.json` gains the new variable.

## 11. Files that change

| File | Change |
|---|---|
| `app/main.py` | Auth dependencies, role checks on routes, error handling on chat and feedback, admin user routes. |
| `app/memory.py` | Ownership checks, real user names, real groups in traces. |
| `app/auth.py` (new) | Token generation and hashing, `Principal`, `current_principal`, `require_role`, admin bootstrap. |
| `app/config.py` | New settings. |
| `infra/schema.sql` | New columns and indexes on `users`. |
| `infra/migrations/001_users_auth.sql`, `001_users_auth_down.sql`, `scripts/migrate_auth.py` (new) | Idempotent `ALTER TABLE` with rollback, and a runner. |
| `scripts/generate_admin_token.py` (new) | Generates the admin token and its hash. |
| `scripts/init_db.py` | Warns if `rag.users` lacks the auth columns. |
| `app/static/js/app.js`, `app/templates/index.html` | Token handling, 401/403 handling, admin-only views. |
| `.env.example`, `infra/ecs-task-definition.json` | New variables and the admin secret. |
| `docs/Postgres tables and fields reference.md`, `docs/error_handling.md` | Document the new columns and error codes. |
| `test/test_auth.py` (new) | 44 tests with a faked database. `retrieval_eval_metrics.py` does not import `Principal`, so it is unaffected. |

`app/graph.py` and `app/vector.py` need no change. They already take the principal as a parameter. In the agent graph the principal stays in graph state and `agent_tools.run_tool` injects it into every tool: the model never supplies tenant, groups or subject, and arguments a tool does not declare are dropped. `get_page`, `get_neighbor_chunks`, `find_documents` and `keyword_search` read Postgres, which has no ACL, so they re-check access with `vector.accessible_chunk_ids` (the same `allowed_groups` / `owner_sub` fields the Pinecone filter uses) and fail closed. See `docs/AGENTIC_RAG.md` section 5.

## 12. Test plan

Authentication:
- No header, malformed header, unknown token: 401.
- Disabled user: 401. Expired token: 401.
- Rotated token: the old one returns 401 immediately.
- 429 after the failed-attempt limit.

Authorization:
- A member on ingest, delete, Pinecone, metrics and every `/api/admin/users` route: 403.
- The admin on the same routes: success.
- A second admin cannot be created. The admin cannot disable themselves.

Isolation:
- Member A reading, posting into or rating member B's conversation or message: 404.
- The admin reading a member's conversation: 200. The admin posting into it: 404.
- Two members chatting in parallel keep separate history.

Secrets:
- The plain token appears nowhere in the database, logs, traces or any response after creation.
- Listing users never returns `token_hash`.

Chat and feedback error handling:
- Bedrock failure: 502 and an error trace. Pinecone failure: 502.
- Database down: 503, and `/health/ready` returns 503.
- Feedback for an unknown message: 404, not 500.

Startup:
- `auth_enabled = false` with `app_env = prod` fails at boot.
- A missing `admin_token_hash` with auth enabled fails at boot.

## 13. Security notes and limits

- A bearer token is a password. It must travel only over HTTPS. The deployment should terminate TLS in front of the app.
- Tokens in `sessionStorage` are readable by any script on the page. The UI already escapes output, and a restrictive `Content-Security-Policy` header is recommended.
- There is no per-member document permission. Everyone signed in can retrieve every ingested page. If some pages must be restricted later, that needs per-document groups, which is a separate design.
- Static tokens give no single sign-on, no MFA and no automatic offboarding. See section 15.

## 14. Assumptions to confirm

1. Metrics are admin only. Members cannot see them.
2. The admin may read, but not write into, members' conversations.
3. Everyone shares the `workspace` document group.
4. Tokens are stored in the database, not in an external identity provider.

## 15. Upgrade path to SSO

All credential checking lives in one function, `current_principal`. If the organisation moves to SSO (Cognito, Okta, Entra), only that function changes: it verifies a JWT against the provider's JWKS and maps a role claim to `admin` or `member`. The routes, the permission matrix, ownership checks and error contract stay the same. The token columns on `users` would then be unused and can be dropped.

---

## 16. Rollout

Do these in order. Steps 1 to 3 touch the database or secrets, so run them yourself in the right environment.

1. **Back up / snapshot the database** (optional but sensible; the migration only adds columns).
2. **Migrate:** `conrag\Scripts\python.exe scripts\migrate_auth.py`. Safe to repeat. Roll back with `--down`. New installs get the columns from `infra/schema.sql` instead.
3. **Create the admin token:** `conrag\Scripts\python.exe scripts\generate_admin_token.py`. Give the printed token to the administrator, and store `ADMIN_TOKEN_HASH` in `.env` locally or in Secrets Manager (`confluence-rag/admin_token_hash`) for ECS.
4. **Set** `APP_ENV=prod` and `AUTH_ENABLED=true` (already in `.env.example` and the ECS task definition).
5. **Deploy / restart.** On startup the app checks the settings and creates the `admin` row.
6. **Sign in as the admin**, open the Users tab and create each member. Send each member their token over a private channel. Tokens are shown once.

Local development without a token: set `APP_ENV=dev` and `AUTH_ENABLED=false`. Every request then runs as the admin, and the app logs a warning at startup.

### What the automated tests do not cover

`test/test_auth.py` fakes the database. The following need a real Postgres and should be checked once after migrating: the single-admin unique index (a second admin is rejected), the ownership joins in `memory.py` (a member cannot read or rate another member's conversation), token expiry in the SQL lookup, and the `ON CONFLICT` upsert in `bootstrap_admin`.

### Known limits
- The failed-attempt limiter is in memory and per process. With several containers each keeps its own count, and behind a load balancer the client address is the balancer's unless forwarded headers are trusted (they are not, because they can be spoofed).
- `/api/pinecone/search` still accepts `groups` and `owner` in the body. It is admin-only and is a debugging tool, so this does not widen access for members.
- The admin token cannot be rotated through the API. Change `ADMIN_TOKEN_HASH` and restart.

