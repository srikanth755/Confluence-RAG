# Load estimate and first measurements: 200 users, max 40 concurrent chats

Measured 2026-12-24 from a developer laptop (i5-8265U, 4 cores / 8 threads, 7.9 GB RAM, torch CPU) against your real
Bedrock, Pinecone and RDS. **Not measured on the AWS app server**; see "Not measured yet".

## 1. Load estimate (Little's law: concurrent = questions/s x seconds per question)

Seconds per question = 34 s, the median of 38 sequential questions in `reports/ragas_full_run.log` (no load).
User behaviour is an assumption; change it in `capacity_model.py`.

| Scenario | Questions/min | Concurrent | Bedrock Converse calls/min (typical 8/question) | Pinecone queries/s | DB checkouts/s |
|---|---|---|---|---|---|
| Normal busy hour (30% of 200 active, 4 q/h each) | 4 | 2.3 | 32 | 0.1 | 0.7 |
| Peak 15 min (60% active, 10 q/h each) | 20 | 11 | 160 | 0.5 | 3.3 |
| Your stress ceiling: 40 concurrent | 71 | 40 | 565 | 1.8 | 12 |

40 concurrent chats is about 4,200 questions an hour, which is far above what 200 people normally generate. It is a
safe ceiling, but only the peak row is a realistic target.

Calls per question, counted from the code: 6 (minimum), 8 (typical), about 16 or more (multi-part question or a failed
answer check). They are planner 1, agent turns 1 to 4, one retrieval grade per search, answer 1 and answer grade 1,
plus 2 ApplyGuardrail calls. Each search is also one local embed, one Pinecone query and one local rerank.

## 2. Measured results

### Bedrock (us.amazon.nova-2-lite-v1:0), 1,000-token prompt, retries OFF so throttling is visible
| Concurrent callers | Calls | Succeeded | Throttled | p50 latency |
|---|---|---|---|---|
| 1 | 6 | 6 | 0 | 0.8 s |
| 10 | 30 | 17 | 13 (43%) | 1.9 s |
| 20 | 60 | 1 | 59 (98%) | n/a |
| 40 | 120 | 1 | 119 (99%) | n/a |

Service Quotas confirm it: **20 requests per minute** for Nova 2 Lite (cross-region and global), adjustable.
Tokens per minute (8,000,000) is not a concern. At 8 calls per question the whole account sustains **about 2.5
questions per minute**, so the peak scenario needs 8x the quota and the 40-concurrent stress needs 28x.
The app retries with adaptive backoff (5 attempts), which slows throttled requests and, with the 40 s agent
deadline, turns them into degraded or failed answers. The guardrail's ApplyGuardrail quota was not checked.

### Local BGE models on this CPU (in the app process)
| Operation | Single caller | Under concurrency |
|---|---|---|
| Embed one query | 0.69 s wall, 2.6 CPU-s | throughput caps at about 2.3 embeds/s; p50 1.7 s at 4 callers, 6.9 s at 16, **16.2 s at 40** |
| Rerank 10 chunks (about 960 chars each) | 36 to 51 s wall, **191 CPU-s** | 1 caller 36 s; 4 callers p50 60 s; **8 callers p50 138 s** |
| Load both models | 63 s | n/a |

Stored traces agree (`rag.query_traces`, only 9 rows): rerank p50 = 109 s, p95 = 173 s per question, against LLM
p50 = 2.7 s and Pinecone p50 = 0.45 s. The reranker dominates question latency.

**Bug found:** with 2 to 8 concurrent rerank calls, 6 of 14 failed with `RuntimeError: Already borrowed` (the shared
HuggingFace tokenizer is not thread-safe). `rerank()` catches it and silently returns vector order, so under load
answers get worse with no error shown to the user or counted in metrics. Embedding showed no such errors at 40.

CPU needed at 1.5 searches per question and this CPU's cost: normal hour about 19 cores, peak about 97 cores, stress
about 340 cores. A server core may be 1.5 to 3 times faster, and cost scales with the number of candidate chunks and
their length. It is still far outside a CPU-only box, so the reranker needs a design change, not a bigger instance.

### Pinecone, same query as the app (top_k 90 with ACL filter), read-only
| Concurrent | Calls | Errors | p50 | p95 |
|---|---|---|---|---|
| 1 | 6 | 0 | 0.31 s | 2.5 s |
| 10 | 30 | 0 | 0.35 s | 2.8 s |
| 20 | 60 | 0 | 0.36 s | 2.9 s |
| 40 | 120 | 0 | 0.51 s | 4.1 s |

28 queries per second at 40 callers; need is under 2 per second. Not a bottleneck. The p95 includes first-connection setup.

### Postgres pool (max 5), 6 short read transactions per simulated question
This laptop is about 1.0 s per round trip from RDS, so absolute latencies are meaningless. The shape is real: the pool
serves 5 checkouts at a time (about 4.5/s here), so at 10, 20 and 40 callers 99% of checkouts queued and latency grew
linearly (p50 13 s, 26 s, 53 s). No timeouts at the 15 s limit per checkout. In-region (1 to 3 ms per query) the same pool
handles hundreds of checkouts per second, and the need is about 12 per second at stress, so it should hold, but
`check_connection` on every checkout adds a second round trip, and pool size 5 leaves no margin. Re-measure on the server.

### Health check under 40 concurrent sync requests (mock server with the same threading model)
FastAPI runs every `def` endpoint in a shared 40-thread pool, and `/health/live` is a `def` too. With 40 chats in
flight, `/health/live` waited **3.0 s** behind a 5 s fake chat (about 0.0 s when idle). With real 30 to 120 s chats
that wait is tens of seconds, longer than the ECS health check's 5 s timeout, so the task would be marked unhealthy and
replaced in the middle of the load. This confirms the mechanism, not your server's numbers.

## 3. Priorities from these results
1. **Bedrock requests-per-minute quota** (20): request an increase for the chat model and check the guardrail quota. Cut
   calls per question (merge the planner into the agent turn, drop per-search retrieval grading, skip answer grading for
   high-confidence answers). Add a per-process concurrency limiter in front of Bedrock so excess users queue instead of
   all being throttled.
2. **Reranker**: move it off the request CPU (GPU instance, a separate service, or a managed rerank API), or cut
   candidates (30 to 10) and `max_length` (1024 to 512). Serialise or lock access to the tokenizer so concurrent calls
   stop silently skipping reranking.
3. **Thread pool and health checks**: raise the anyio limiter, make `/health/live` an `async def` (it needs no thread),
   and limit concurrent chats with a queue so overload returns a clear "busy" answer.
4. **Capacity**: several app tasks behind the load balancer, each with enough RAM for both models (about 5 GB) or the
   models moved out of the app process. The sample task definition (0.5 vCPU, 1 GB) cannot hold them.
5. **DB pool**: raise `max_size` (for example 20) and drop `check_connection` in favour of a cheaper health check.

## 4. Not measured yet
* End-to-end `/api/chat` at 40 concurrent on the **deployed server**. It needs the server URL and a throwaway member
  token, and it spends real Bedrock tokens:
  `conrag\Scripts\python.exe -m scaling.loadtest --base-url https://HOST --token rag_xxx --stages 1,10,20,40`
  (the load generator is validated against the mock server).
* The same CPU probe on the server's hardware: `python -m scaling.probe_components --only bge,db`.
* Real usage patterns: the trace table has 9 rows, so the user-behaviour numbers above are assumptions.

## 5. Files (all in `scaling/`)
`capacity_model.py` (estimate), `probe_components.py` (dependency probes), `loadtest.py` (end-to-end load test),
`mock_server.py` (harness check), `trace_stats.py` (read-only trace summary), `bedrock_quota.py` (read-only quota
lookup), `results/*.json` and logs (raw numbers).
