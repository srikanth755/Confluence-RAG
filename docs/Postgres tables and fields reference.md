# Postgres tables and fields reference

Dec 17, 2026 · @sai

The 10 tables in `postgres_schema.sql` (schema `rag`) fall into three groups: what was ingested, chat and memory, and logs. Each table below lists its fields, then one example row. Every example row comes from the same story, so the ids match across tables.

## The example story

1. An ingestion run loads the Confluence page **VPN Setup Guide** (page id `98765432`, space `IT`). One of its chunks is `98765432#0003`, about setting up VPN on a Mac.
2. A user, Asha, opens a chat and asks: “How do I set up VPN on my Mac?”
3. The system finds that chunk in Pinecone, answers with a citation, and logs the trace.
4. Asha gives the answer a thumbs up. From the chat, the system also remembers that Asha uses a Mac.

Ids used throughout:

| Thing | Id |
| --- | --- |
| Ingestion run | `7f3c9a2e-1b4d-4c8e-9a6f-2d5e8b1c4a07` |
| Document (VPN Setup Guide) | `3b9e1f42-6c7a-4d1e-8b2f-9a0c5d7e6f13` |
| Chunk | `98765432#0003` |
| User (Asha) | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| Conversation | `5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9` |
| User message / assistant message | `1041` / `1042` |
| Query trace | `a9b8c7d6-e5f4-4a3b-9c2d-1e0f9a8b7c6d` |

Enum values used by several tables:

| Enum | Values |
| --- | --- |
| `doc_status` | pending, ingested, failed, deleted |
| `run_status` | running, succeeded, partial, failed |
| `message_role` | system, user, assistant, tool |
| `trace_status` | ok, no\_results, error |

## Source registry

These three tables record what is in Pinecone and where it came from. In each table below, the last column is the example row.

### ingestion\_runs

One row per ingestion job, such as a manual load, a nightly sync or a full re-index.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| run\_id | uuid, PK | Unique id of the run | `7f3c9a2e-1b4d-4c8e-9a6f-2d5e8b1c4a07` |
| trigger | text | What started the run: manual, scheduled or reindex | manual |
| status | run\_status | Outcome of the run | succeeded |
| embedding\_model | text | Model used to embed the chunks | text-embedding-3-small |
| embedding\_dim | int | Vector size of that model | 1536 |
| chunking\_config | jsonb | Settings used to split pages | `{"strategy":"heading","max_tokens":500,"overlap":50}` |
| pinecone\_index | text | Index the vectors went to | confluence-rag |
| pinecone\_namespace | text | Namespace inside that index | confluence-dev |
| docs\_seen | int | Pages read in this run | 10 |
| docs\_changed | int | Pages whose content changed and were re-embedded | 10 |
| chunks\_upserted | int | Vectors written to Pinecone | 142 |
| chunks\_deleted | int | Old vectors removed | 0 |
| errors | jsonb | Per-page errors | `[]` |
| started\_at | timestamptz | When the run began | 2026-12-17 09:00:00+00 |
| finished\_at | timestamptz | When it ended (null while running) | 2026-12-17 09:03:41+00 |

### documents

One row per Confluence page.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| document\_id | uuid, PK | Internal id of the page | `3b9e1f42-6c7a-4d1e-8b2f-9a0c5d7e6f13` |
| confluence\_page\_id | text, unique | Page id from Confluence | 98765432 |
| space\_key | text | Confluence space | IT |
| title | text | Page title | VPN Setup Guide |
| url | text | Link to the page | https://yourcompany.atlassian.net/wiki/spaces/IT/pages/98765432 |
| source\_file | text | Export file it was loaded from | vpn-setup-guide.html |
| confluence\_version | int | Page version number in Confluence | 7 |
| author | text | Last editor in Confluence | Ravi Kumar |
| labels | text\[\] | Confluence labels | `{vpn,onboarding}` |
| content\_hash | text | SHA-256 of the cleaned text; unchanged hash means skip re-embedding | `e3b0c442…b855` |
| char\_count | int | Length of the cleaned text | 18420 |
| chunk\_count | int | Chunks made from this page | 14 |
| status | doc\_status | Ingestion state | ingested |
| last\_error | text | Last failure message | null |
| source\_updated\_at | timestamptz | Last modified in Confluence | 2026-11-30 14:12:00+00 |
| last\_run\_id | uuid, FK to ingestion\_runs | Run that last processed it | `7f3c9a2e-1b4d-4c8e-9a6f-2d5e8b1c4a07` |
| ingested\_at | timestamptz | When it was last embedded | 2026-12-17 09:01:12+00 |
| created\_at | timestamptz | Row created | 2026-12-17 09:00:05+00 |
| updated\_at | timestamptz | Row last changed (set by trigger) | 2026-12-17 09:01:12+00 |

### chunks

One row per chunk. Each row is one Pinecone record, and `chunk_id` is that record's id.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| chunk\_id | text, PK | `<page id>#<chunk number>`, same as the Pinecone id | 98765432#0003 |
| document\_id | uuid, FK to documents | Page this chunk belongs to | `3b9e1f42-6c7a-4d1e-8b2f-9a0c5d7e6f13` |
| chunk\_index | int | Position of the chunk in the page, from 0 | 3 |
| heading\_path | text | Headings above the chunk | VPN Setup Guide > macOS > Install the client |
| content | text | Full chunk text | Download the GlobalProtect client from the Self Service app, then enter vpn.yourcompany.com as the portal… |
| token\_count | int | Tokens in the chunk | 412 |
| content\_hash | text | Hash of this chunk's text | `9f86d081…0f00a08` |
| embedding\_model | text | Model that embedded it | text-embedding-3-small |
| pinecone\_namespace | text | Namespace it lives in | confluence-dev |
| run\_id | uuid, FK to ingestion\_runs | Run that wrote it | `7f3c9a2e-1b4d-4c8e-9a6f-2d5e8b1c4a07` |
| created\_at | timestamptz | Row created | 2026-12-17 09:01:10+00 |

A page can't have two chunks with the same `chunk_index`. Deleting a document deletes its chunks.

## Chat and memory

These four tables hold who is chatting, what was said, and what the system remembers. Short-term memory is `conversations.summary` plus the latest `messages`. Long-term memory is `user_memories`.

### users

One row per person who uses the assistant.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| user\_id | uuid, PK | Internal user id | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| external\_id | text, unique | Id from your sign-in provider, such as Cognito or SSO | cognito\|a81f22c0 |
| email | text, unique | Email address | asha@yourcompany.com |
| display\_name | text | Name shown in the app | Asha |
| preferences | jsonb | Answer settings | `{"answer_style":"concise"}` |
| created\_at | timestamptz | First seen | 2026-12-01 08:30:00+00 |
| last\_seen\_at | timestamptz | Most recent authenticated request (updated at most once a minute) | 2026-12-17 10:15:02+00 |
| role | text | `admin` or `member`. Only one admin can exist (unique partial index) | member |
| token\_hash | text, unique | SHA-256 of the user's bearer token. The token itself is never stored | `9f86d081884c7d65…` |
| is\_active | boolean | `false` disables sign-in; history is kept | true |
| token\_expires\_at | timestamptz, null | When the token stops working; null means never | 2027-03-01 00:00:00+00 |
| token\_rotated\_at | timestamptz | When the token was last issued or changed | 2026-12-22 09:00:00+00 |

### conversations

One row per chat session.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| conversation\_id | uuid, PK | Chat session id | `5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9` |
| user\_id | uuid, FK to users | Owner of the chat | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| title | text | Short title for the chat list | Mac VPN setup |
| summary | text | Rolling summary of older turns, sent to the LLM instead of the full history | Asha asked how to set up VPN on a Mac; was pointed to the GlobalProtect steps in the VPN Setup Guide. |
| summary\_upto\_msg | bigint, FK to messages | Last message folded into the summary | 1042 |
| is\_archived | boolean | Hidden from the chat list | false |
| created\_at | timestamptz | Chat started | 2026-12-17 10:14:50+00 |
| updated\_at | timestamptz | Last activity (set by trigger) | 2026-12-17 10:15:02+00 |

### messages

One row per turn. The app loads the last few rows of a conversation as chat history. The example row is the assistant's answer (1042). The question before it is row 1041, with role `user`.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| message\_id | bigint, PK, auto | Increasing id, so ordering is cheap | 1042 |
| conversation\_id | uuid, FK to conversations | Chat it belongs to | `5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9` |
| role | message\_role | Who wrote it | assistant |
| content | text | Message text | Install GlobalProtect from Self Service, then enter vpn.yourcompany.com as the portal and sign in with SSO. |
| citations | jsonb | Sources shown with an answer (assistant only) | `[{"chunk_id":"98765432#0003","title":"VPN Setup Guide","url":"https://…/98765432"}]` |
| token\_count | int | Tokens in the message | 58 |
| created\_at | timestamptz | When it was sent | 2026-12-17 10:15:02+00 |

### user\_memories

One row per fact remembered about a user across conversations.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| memory\_id | uuid, PK | Memory id | `d4c3b2a1-0f9e-4d8c-b7a6-5f4e3d2c1b0a` |
| user\_id | uuid, FK to users | Who the fact is about | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| content | text | The fact, in one sentence | Uses a MacBook (macOS). |
| category | text | preference, profile or fact | profile |
| importance | smallint, 1 to 5 | How strongly to weigh it when building the prompt | 3 |
| source\_message\_id | bigint, FK to messages | Message the fact came from | 1041 |
| is\_active | boolean | False once the fact is outdated or removed | true |
| created\_at | timestamptz | When it was learned | 2026-12-17 10:15:03+00 |
| updated\_at | timestamptz | Last changed (set by trigger) | 2026-12-17 10:15:03+00 |
| expires\_at | timestamptz | Optional expiry | null |

## Logging and evaluation

These three tables record how each answer was produced and whether it helped. Together they let you trace a bad answer back to the query, the chunks and the model.

### query\_traces

One row per question answered, covering the whole agent run for that turn (planner, tool calls, answer check). In agentic mode the timing and token fields are totals across all steps of the run.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| trace\_id | uuid, PK | Trace id | `a9b8c7d6-e5f4-4a3b-9c2d-1e0f9a8b7c6d` |
| conversation\_id | uuid, FK to conversations | Chat it happened in | `5e6f7a8b-9c0d-4e1f-a2b3-c4d5e6f7a8b9` |
| user\_message\_id | bigint, FK to messages | The question | 1041 |
| assistant\_message\_id | bigint, FK to messages | The answer | 1042 |
| user\_id | uuid, FK to users | Who asked | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| original\_query | text | Question as typed | How do I set up VPN on my Mac? |
| rewritten\_query | text | The last search query the agent ran (its own standalone rewrite), or the question if it never searched | macOS VPN client setup GlobalProtect |
| embedding\_model | text | Model that embedded the query | text-embedding-3-small |
| pinecone\_index | text | Index searched | confluence-rag |
| pinecone\_namespace | text | Namespace searched | confluence-dev |
| top\_k | int | Results requested | 8 |
| metadata\_filter | jsonb | Filter sent to Pinecone | `{"space_key":{"$eq":"IT"}}` |
| reranker\_model | text | Reranker, if any | null |
| llm\_model | text | Model that wrote the answer | claude-sonnet-5-5 |
| prompt\_tokens | int | Input tokens summed over the turn's LLM calls: planner, agent turns, retrieval and answer graders, and the final answer (not history summaries) | 3120 |
| completion\_tokens | int | Output tokens summed over the same calls | 58 |
| cost\_usd | numeric(10,6) | Cost of this turn | 0.010230 |
| embed\_latency\_ms | int | Time spent embedding queries, summed over all searches | 85 |
| retrieval\_latency\_ms | int | Time for the Pinecone and keyword searches, summed | 140 |
| rerank\_latency\_ms | int | Time spent reranking, summed | null |
| llm\_latency\_ms | int | Time of the final answer call plus the agent's own tool-calling turns (planner and grader time are not included) | 1850 |
| total\_latency\_ms | int | End to end | 2190 |
| status | trace\_status | `ok` (answered, or the agent asked a clarifying question), `no_results` (no evidence found) or `error` | ok |
| error\_message | text | Error, if any | null |
| app\_version | text | App build that served it | 0.1.0 |
| agent\_trace | jsonb | Agentic runs: planner intent and sub-questions, every tool call (name, arguments, latency, hit count, retrieval grade), step and tool counts, whether the deadline was hit, the answer grade and retry count, agent token totals. Added by migration `002` (`python scripts/migrate_agent_trace.py`); null on older rows. See [AGENTIC_RAG.md](AGENTIC_RAG.md#7-observability-and-stored-traces). | `{"intent":"document_question","agent_steps":2,"agent_log":[...]}` |
| created\_at | timestamptz | When it ran | 2026-12-17 10:15:02+00 |

The model name and cost above are illustrative.

### retrieved\_chunks

One row per chunk returned by the agent's search tools (`search_confluence`, `keyword_search`) during a turn, across all searches and without duplicates. The primary key is `(trace_id, rank)`. `chunk_id` is not a foreign key, so these logs survive re-indexing. Pages read with `get_page`, neighbour chunks from `get_neighbor_chunks` and web results are not listed here; they appear in `query_traces.agent_trace`.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| trace\_id | uuid, FK to query\_traces | Trace it belongs to | `a9b8c7d6-e5f4-4a3b-9c2d-1e0f9a8b7c6d` |
| rank | int | Order in which the chunk first appeared across the turn's searches, 1 = first (not a single score ranking when the agent searched more than once) | 1 |
| chunk\_id | text | Pinecone record id | 98765432#0003 |
| document\_id | uuid | Page it came from | `3b9e1f42-6c7a-4d1e-8b2f-9a0c5d7e6f13` |
| vector\_score | real | Pinecone similarity score (for keyword hits, the full-text rank) | 0.874 |
| rerank\_score | real | Reranker score, if any | null |
| used\_in\_prompt | boolean | Among the passages sent to the final answer call (at most `AGENT_MAX_PASSAGES`) | true |
| cited\_in\_answer | boolean | Shown as a source in the answer | true |

### feedback

One row per thumbs up or down. A user can rate a message once.

| Field | Type | Meaning | Example row |
| --- | --- | --- | --- |
| feedback\_id | uuid, PK | Feedback id | `0b1c2d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e` |
| message\_id | bigint, FK to messages | Answer being rated | 1042 |
| trace\_id | uuid, FK to query\_traces | Trace behind that answer | `a9b8c7d6-e5f4-4a3b-9c2d-1e0f9a8b7c6d` |
| user\_id | uuid, FK to users | Who rated it | `c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f` |
| rating | smallint | 1 = thumbs up, -1 = thumbs down | 1 |
| reason | text | For thumbs down: wrong\_answer, not\_found, outdated or other | null |
| comment | text | Free text | Worked, thanks |
| created\_at | timestamptz | When it was given | 2026-12-17 10:16:20+00 |
