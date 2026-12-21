# Scheduled Sync, Document Status and Pinecone Endpoints

Diagrams are Mermaid and render on GitHub and in VS Code (Markdown Preview Mermaid Support).

## 1. Ways to schedule a job

| # | Option | Where the schedule lives | Isolated from chat | Survives instance rebuild | Needs migration | Chosen |
|---|---|---|---|---|---|---|
| 1 | GitHub Actions cron on the self-hosted EC2 runner | Repo | No (`docker exec`) | Yes | No | **Yes** |
| 2 | Cron on the EC2 instance | The instance | No | No | No | |
| 3 | EventBridge Scheduler to SSM Run Command to EC2 | AWS | No | Yes | No | |
| 4 | EventBridge Scheduler to ECS RunTask | AWS | Yes | Yes | Yes (ECS, secrets to AWS) | |
| 5 | APScheduler inside the app | Code | No | Yes | No | |

## 2. Final setup: end to end

```mermaid
flowchart TD
    A["GitHub cron 30 20 * * * UTC = 02:00 IST<br/>or manual Run workflow"] --> B["Wait for concurrency group<br/>confluence-rag-deployment"]
    B --> C["Self-hosted runner on EC2"]
    C --> D{"Container confluence-rag running?"}
    D -- No --> X["Fail the run"]
    D -- Yes --> E["docker exec confluence-rag<br/>python -m worker.sync"]
    E --> F["Confluence, Bedrock, Pinecone, PostgreSQL"]
    E --> G["JSON summary and exit code<br/>1 if any page failed"]
```

Files: `.github/workflows/scheduled-sync.yaml`, `worker/sync.py`.

## 3. Sync logic

```mermaid
flowchart TD
    S["worker.sync starts"] --> L["List every current page in all visible spaces<br/>list_all_page_ids"]
    L -- listing fails --> LF["Log error, count 1 failure,<br/>continue with known pages"]
    L --> N{"Page ID in rag.documents?"}
    N -- No --> NI["ingest_page trigger=scheduled<br/>counted as discovered_new"]
    N -- Yes --> K["Known pages"]
    LF --> K
    K --> R["For each row in rag.documents<br/>including status deleted"]
    R --> Q["get_page_details"]
    Q -- 200 --> I["ingest_page trigger=scheduled"]
    I --> I1{"Hash unchanged and status ingested?"}
    I1 -- Yes --> SK["skipped"]
    I1 -- No --> I2{"Was status deleted?"}
    I2 -- Yes --> RS["restored"]
    I2 -- No --> IN["ingested"]
    Q -- 404 --> D1{"Status already deleted?"}
    D1 -- Yes --> SD["still_deleted"]
    D1 -- No --> DP["delete_page<br/>counted as deleted"]
    Q -- "401, 403, 5xx, timeout" --> FL["failed<br/>nothing is deleted"]
    NI --> OUT["Print JSON summary"]
    SK --> OUT
    RS --> OUT
    IN --> OUT
    SD --> OUT
    DP --> OUT
    FL --> OUT
```

## 4. Ingest of one page

```mermaid
flowchart TD
    A["ingest_page page_id, trigger"] --> B["fetch_page: details and HTML"]
    B --> C{"status ingested, same hash, not force?"}
    C -- Yes --> SK["Return skipped"]
    C -- No --> D["Insert rag.ingestion_runs with trigger<br/>Upsert rag.documents status=pending"]
    D --> E["Chunk by section, embed with Bedrock"]
    E --> F["Upsert vectors to Pinecone in batches of 50"]
    F --> G["Delete stale chunk vectors<br/>Replace rag.chunks rows"]
    G --> H["rag.documents status=ingested<br/>ingestion_runs status=succeeded"]
    E -- error --> P
    F -- error --> P
    G -- error --> P["_purge_chunks: delete the document's vectors<br/>and rag.chunks rows"]
    P --> Z["rag.documents status=failed<br/>ingestion_runs status=failed"]
```

## 5. Document status

```mermaid
stateDiagram-v2
    [*] --> pending: ingest starts
    pending --> ingested: chunks stored
    pending --> failed: error, vectors purged
    ingested --> pending: re-ingest after change
    ingested --> deleted: 404 in sync or DELETE endpoint, vectors purged
    failed --> pending: next sync retries
    deleted --> pending: page exists again, sync re-ingests
```

## 6. Retrieval

```mermaid
flowchart TD
    Q["Question or POST /api/pinecone/search"] --> V["Embed the question"]
    V --> S["Pinecone query, top_k = limit x 3<br/>namespace tenant-NAME<br/>ACL filter: allowed_groups or owner_sub"]
    S --> P["Look up document_ids in rag.documents"]
    P --> F{"Document status ingested?"}
    F -- No --> DR["Drop the match"]
    F -- Yes --> K["Keep the match"]
    K --> T["Trim to limit"]
    T --> R["Return matches"]
```

## 7. API endpoints

```mermaid
flowchart LR
    subgraph pinecone["Tag: pinecone"]
        E1["GET /api/pinecone/namespaces"] --> V1["vector.list_namespaces"]
        E2["GET /api/pinecone/indexes"] --> V2["vector.list_indexes"]
        E3["GET /api/pinecone/projects"] --> V3["vector.list_projects<br/>needs admin credentials"]
        E4["POST /api/pinecone/upsert"] --> V4["vector.upsert"]
        E5["POST /api/pinecone/search"] --> V5["vector.search"]
    end
    subgraph docs["Documents"]
        E6["DELETE /api/documents/page_id"] --> V6["worker.ingest.delete_page"]
    end
```
