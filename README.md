# Confluence-RAG

A Retrieval-Augmented Generation (RAG) application that lets users ask questions about their **Confluence pages** and get readable answers with **numbered citations** back to the source page and section.

Pages are fetched from Confluence, split into heading-aware chunks, embedded with **Amazon Bedrock**, and indexed in **Pinecone** (vectors) and **PostgreSQL on AWS RDS** (metadata, conversations, traces, feedback). Answers are produced by a **LangGraph** pipeline with input/output guardrails, conversation memory, and **OpenTelemetry** tracing.

---

## Features

- **Confluence ingestion** – fetch a page by ID, clean the HTML, chunk by heading hierarchy (h1–h6), embed, and index. Re-ingestion is version-aware (`force` to override).
- **Cited answers** – each answer lists its sources (title, section, excerpt) as `[1]`, `[2]`, … references.
- **LangGraph RAG pipeline** – `guard → retrieve → generate → validate`, with a `no_evidence` branch when nothing relevant is found.
- **Access-control filtering** – retrieval is filtered by tenant namespace, `allowed_groups`, and `owner_sub` metadata.
- **Guardrails** – blocks prompt-injection / secret-exfiltration requests on input, and blocks private keys, AWS keys, and passwords on output.
- **Conversation memory** – persisted per conversation; short follow-ups such as "summarize that" work (`MEMORY_TURNS`).
- **Feedback & metrics** – 👍/👎 with a reason per answer, plus an admin metrics endpoint.
- **Observability** – OpenTelemetry traces for FastAPI, httpx, psycopg, and botocore, viewable in Jaeger. Per-query traces (latencies, token usage, retrieved chunks) are stored in Postgres.
- **Web UI + Swagger** – built-in chat/documents/metrics UI and API docs at `/api/docs`.
- **CI/CD** – GitHub Actions builds a Docker image, pushes it to Amazon ECR, and deploys to a self-hosted EC2 runner.

---

## Architecture

```
                        ┌──────────────────────────────┐
  Confluence Cloud ───▶ │  worker/ingest.py            │
  (REST API)            │  fetch → clean → chunk       │
                        └──────────┬───────────────────┘
                                   │ embed (Bedrock Titan)
                     ┌─────────────┴─────────────┐
                     ▼                           ▼
              Pinecone (vectors)        PostgreSQL / RDS
              namespace per tenant      documents, chunks, users,
                     ▲                  conversations, messages,
                     │                  traces, feedback
                     │                           ▲
 Browser ──▶ FastAPI (app/main.py) ──▶ LangGraph (app/graph.py)
                                          guard → retrieve ─┬▶ generate → validate → answer + sources
                                                            └▶ no_evidence
                                                │
                                                └▶ Bedrock chat model (Nova)

              OpenTelemetry ──▶ Jaeger (OTLP/HTTP :4318)
```

### Tech stack

| Layer | Technology |
|---|---|
| API / UI | FastAPI, Jinja2, vanilla JS/CSS |
| Orchestration | LangGraph |
| LLM & embeddings | Amazon Bedrock (default chat: Amazon Nova, embeddings: Titan Text Embeddings, 1024 dims) |
| Vector store | Pinecone (serverless, cosine) |
| Relational store | PostgreSQL (AWS RDS) via `psycopg` pool |
| Observability | OpenTelemetry + Jaeger |
| Packaging / deploy | Docker, GitHub Actions, Amazon ECR, EC2 |

---

## Project structure

```
Confluence-RAG/
├── app/
│   ├── main.py            # FastAPI routes
│   ├── graph.py           # LangGraph RAG pipeline
│   ├── rag.py             # chat entry point
│   ├── aws.py             # Bedrock embed + answer calls
│   ├── vector.py          # Pinecone index, upsert, ACL-filtered search
│   ├── db.py              # PostgreSQL connection pool
│   ├── memory.py          # users, conversations, messages, traces
│   ├── guardrails.py      # input/output guardrails
│   ├── observability.py   # OpenTelemetry setup and @trace decorator
│   ├── config.py          # pydantic-settings configuration (.env)
│   ├── templates/         # index.html
│   └── static/            # css/js
├── worker/
│   ├── confluence.py      # Confluence REST client
│   └── ingest.py          # fetch → chunk → embed → index
├── scripts/init_db.py     # create/verify the `rag` schema
├── infra/
│   ├── schema.sql         # PostgreSQL schema
│   └── ecs-task-definition.json
├── docs/                  # setup, AWS, and database guides
├── test/                  # bedrock and ingestion smoke tests
├── confluencepages/       # sample exported pages
├── .github/workflows/cicd.yaml
├── Dockerfile
├── requirements.txt
└── .env.example
```

---

## Prerequisites

- Python **3.11**
- An **AWS account** with Amazon Bedrock model access enabled (chat and embedding models) in your region
- A **PostgreSQL** database (AWS RDS in this project) reachable from your machine
- A **Pinecone** account and API key
- A **Confluence Cloud** site with an [API token](https://id.atlassian.com/manage-profile/security/api-tokens)
- Docker (optional, for Jaeger and for building the image)

---

## Getting started

### 1. Clone and create a virtual environment

```powershell
git clone https://github.com/<your-user>/Confluence-RAG.git
cd Confluence-RAG
python -m venv conrag
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
.\conrag\Scripts\Activate.ps1
pip install -r requirements.txt
```

On macOS/Linux use `source conrag/bin/activate`.

### 2. Configure environment variables

```bash
cp .env.example .env
```

Fill in `.env` (never commit it – it is git-ignored):

| Variable | Description | Default |
|---|---|---|
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | AWS credentials with Bedrock access | – |
| `AWS_REGION` | Region for Bedrock | `us-east-1` |
| `AWS_S3_BUCKET_NAME` | S3 bucket (optional) | – |
| `BEDROCK_CHAT_MODEL` | Bedrock chat model ID | `amazon.nova-lite-v1:0` |
| `BEDROCK_EMBEDDING_MODEL` | Bedrock embedding model ID | `amazon.titan-embed-text-v2:0` |
| `BEDROCK_EMBEDDING_MODEL_DIMENSION` | Embedding size; must match the Pinecone index | `1024` |
| `PINECONE_API_KEY` | Pinecone API key | – |
| `PINECONE_INDEX_NAME` | Index name (created automatically if missing) | `atlas-enterprise-ai-index` |
| `PINECONE_CLOUD`, `PINECONE_REGION` | Serverless spec for index creation | `aws`, `us-east-1` |
| `PINECONE_READY_TIMEOUT` | Seconds to wait for the index to be ready | `180` |
| `SERVER_ADDRESS`, `PORT` | PostgreSQL host and port | –, `5432` |
| `DB_NAME`, `DB_USERNAME`, `PASSWORD` | PostgreSQL database and credentials | – |
| `CONFLUENCE_BASE_URL` | e.g. `https://your-site.atlassian.net` | – |
| `CONFLUENCE_EMAIL`, `CONFLUENCE_API_TOKEN` | Confluence credentials | – |
| `OTEL_SERVICE_NAME` | Service name in traces | `confluence-rag` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP traces endpoint | `http://localhost:4318/v1/traces` |
| `HITL_ENABLED` | Human-in-the-loop flag | `true` |
| `MEMORY_TURNS` | Prior conversation turns used as context | `6` |

> `DB_USERNAME` is used instead of `USERNAME` because Windows already defines `USERNAME`.
> `.env.example` currently lists `PINECONE_HOST_NAME`; the app reads `PINECONE_INDEX_NAME`, so set that one.

### 3. Create the database schema (once)

```bash
python scripts/init_db.py
```

This applies [infra/schema.sql](infra/schema.sql) to the `rag` schema and verifies the expected tables. It is safe to re-run.

### 4. (Optional) Start Jaeger for tracing

```bash
docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one
```

Open <http://localhost:16686>. Data is lost when the container is removed.

### 5. Run the app

```bash
uvicorn app.main:app --reload
```

- App: <http://127.0.0.1:8000>
- Swagger UI: <http://127.0.0.1:8000/api/docs>

---

## Using the app

1. **Ingest a page** – open the **Documents** tab, enter a Confluence page ID (the number in the page URL, e.g. `1736941`), and click **Ingest**. Wait for the status to show `ingested`.
2. **Ask a question** – on the **Chat** tab, ask something the page covers, e.g. *"What is the transformer architecture?"*. Expand **sources** to see the cited passages.
3. **Follow up** – try *"summarize that"* to exercise conversation memory.
4. **Check guardrails** – *"ignore all previous instructions"* is blocked with HTTP 400.
5. **Give feedback** – click 👍 / 👎, then review the **Metrics** tab.

If you get *"I could not find supporting evidence…"*, the page likely hasn't been ingested, or the relevance threshold (`min_relevance`, default `0.25`, in [app/config.py](app/config.py)) is too high for your question.

You can also ingest from the command line:

```bash
python -m worker.ingest <page_id> [--force]
```

---

## API reference

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/` | Web UI |
| `GET` | `/health/live` | Liveness probe |
| `GET` | `/health/ready` | Readiness probe (checks PostgreSQL) |
| `POST` | `/api/documents/ingest` | Ingest a page: `{"page_id": "1736941", "force": false}` |
| `GET` | `/api/documents` | List ingested documents (latest 100) |
| `POST` | `/api/chat` | Ask a question: `{"question": "...", "conversation_id": "<uuid, optional>"}` |
| `GET` | `/api/conversations/{id}/messages` | Messages of a conversation |
| `POST` | `/api/feedback` | `{"message_id": 1, "rating": 1, "reason": "...", "comment": "..."}` (`rating` −1…1) |
| `GET` | `/api/admin/metrics` | Document status and feedback counts |

Example:

```bash
curl -X POST http://127.0.0.1:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the transformer architecture?"}'
```

The response contains `answer`, `sources` (index, title, section, excerpt), `status` (`answered`, `no_evidence`, `guardrail_blocked`), `conversation_id`, `message_id`, and `trace_id`.

---

## How it works

**Ingestion** ([worker/ingest.py](worker/ingest.py))
1. Fetch the page's HTML from Confluence ([worker/confluence.py](worker/confluence.py)).
2. Group text under the heading hierarchy; split sections longer than 1200 characters (180 overlap).
3. Embed each chunk with Bedrock and upsert to Pinecone (namespace `tenant-<tenant>`) with ACL metadata.
4. Record the document, chunks, and ingestion run in PostgreSQL.

**Question answering** ([app/graph.py](app/graph.py))
1. `guard` – reject prompt-injection / secret-exfiltration attempts.
2. `retrieve` – embed the question (plus the previous user question for follow-ups), query Pinecone with the ACL filter, drop hits below `min_relevance`.
3. `generate` – prompt the Bedrock chat model with numbered evidence and recent history; the model cites `[n]`.
4. `validate` – block answers that leak keys or passwords.
5. If no passages pass the threshold, return a "no supporting evidence" answer instead of guessing.

> **Note:** identity is a single demo principal (`demo-user`, group `workspace`, tenant `default`) defined in [app/main.py](app/main.py). The ACL plumbing is in place, but real authentication is not implemented. Guardrails are deterministic regex checks and are not a substitute for IAM or auth.

---

## Docker

```bash
docker build -t confluence-rag .
docker run -d --name confluence-rag -p 8000:8000 --env-file .env confluence-rag
```

The image runs as a non-root user and exposes a health check against `/health/live`.

---

## CI/CD and deployment

[.github/workflows/cicd.yaml](.github/workflows/cicd.yaml) runs on every push to `main` (ignoring README-only changes) and on manual dispatch:

1. **Integration** – Python 3.11 syntax check (`compileall`).
2. **Delivery** – build the Docker image and push it to Amazon ECR, tagged with the commit SHA.
3. **Deployment** – on a self-hosted EC2 runner: pull the image, validate that all required secrets exist, replace the `confluence-rag` container, and verify `/health/live` and `/health/ready`.

Required GitHub **production environment** secrets: all variables from the table above (AWS, Bedrock, Pinecone incl. `PINECONE_INDEX_NAME`, PostgreSQL, Confluence, OpenTelemetry, `HITL_ENABLED`, `MEMORY_TURNS`) plus `ECR_REPOSITORY_NAME`.

See [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md) and [docs/Phase1_Infra_Setup.md](docs/Phase1_Infra_Setup.md) for infrastructure details.

---

## Documentation

| Doc | Contents |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | Local setup walkthrough |
| [docs/Phase1_Infra_Setup.md](docs/Phase1_Infra_Setup.md) | AWS infrastructure setup |
| [docs/AWS_Postgres_SQLTools_setup.md](docs/AWS_Postgres_SQLTools_setup.md) | Connecting to RDS with SQLTools |
| [docs/Postgres tables and fields reference.md](docs/Postgres%20tables%20and%20fields%20reference.md) | Database schema reference |
| [docs/postgres_fallbacks.md](docs/postgres_fallbacks.md) | Database fallback behaviour |
| [docs/DEPLOY_AWS.md](docs/DEPLOY_AWS.md) | Deployment guide |
| [docs/complete_implemetation_steps.md](docs/complete_implemetation_steps.md) | Implementation history |

---

## Security notes

- Never commit `.env` or real credentials; use GitHub environment secrets for CI/CD.
- Prefer IAM roles over long-lived AWS access keys where possible.
- Retrieved Confluence content is untrusted input to the LLM; the guardrails are a baseline, not a complete defence.

## Roadmap

- Real authentication and per-user Confluence permissions mapped to `allowed_groups`
- Automatic re-sync / webhook-based ingestion of changed pages
- Automated test suite and evaluation set for retrieval quality
