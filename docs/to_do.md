# Things to do

## Permission aware

## scaling
- load test is done, but check once
### LLM and embedding calls
- Rate limits: check your tokens-per-minute and requests-per-minute quotas. Bedrock and OpenAI quotas are often too low by default, so request increases early.
- Retries: add exponential backoff with jitter, and a fallback model or region on throttling. It means that when a request fails, you wait before trying again, roughly doubling the wait each time, and add a bit of randomness to each wait.
- Streaming: stream responses to the client so perceived latency drops.
- Caching: cache embeddings for repeated queries, cache answers for frequent questions (semantic cache), and use prompt caching for long system prompts.
- Agentic loops: the multi-step flow in your AGENTIC_RAG doc multiplies LLM calls per question. Cap the steps, set timeouts and consider cheaper models for routing and rewriting steps.
- Cost controls: add per-user quotas and budget alerts.

### Vector db
- Confirm the vector store can serve concurrent reads. A local Chroma or FAISS file on one box is a risk. Consider pgvector, OpenSearch or Qdrant. Our pinecone can do, set the max in the conninfo.
- Tune the index (HNSW parameters), top-k and reranking cost.
- Keep ingestion separate from query serving, so re-indexing doesn't slow down searches.


### Application architecture
- Make the API stateless. Keep sessions and chat history in Redis or a database, not in process memory.
- Use async I/O end to end, and don't block workers on LLM calls.
- Run multiple workers or containers (gunicorn/uvicorn workers, or ECS/EKS) behind an ALB with health checks.
- Use connection pooling for the database and the vector store.
- Set timeouts everywhere, and add circuit breakers for downstream failures.