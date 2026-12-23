# RAGAS evaluations

This document covers only the evaluation done with the [RAGAS](https://docs.ragas.io) framework, run by
[`app/ragas_eval.py`](../app/ragas_eval.py) on the golden sample set (`eval_data/golden_data_sample.csv`,
38 questions). Retrieval-only and guardrail metrics live in other modules and are not covered here.

Contents

1. [How the evaluation runs](#1-how-the-evaluation-runs)
2. [Metrics](#2-metrics)
3. [Columns used](#3-columns-used)
4. [Results](#4-results)
5. [Reading the results](#5-reading-the-results)
6. [Reproducing](#6-reproducing)

---

## 1. How the evaluation runs

The golden CSV holds only questions and reference answers. RAGAS also needs the system's answer and the passages it
retrieved, so the script produces them first:

1. **Run the real agent** for each question (`app.graph.run`: guard, plan, the agent and tools loop, select, generate,
   check_answer, validate; see [AGENTIC_RAG.md](AGENTIC_RAG.md)). Each row is asked as the user recorded in the golden
   data (subject and ACL groups), and follow-up rows are sent with their chat history. The `contexts` are the passages
   the agent gathered and `select` kept (at most `AGENT_MAX_PASSAGES`), in citation order.
2. **Score** each answered row with the four RAGAS metrics below.
3. **Write** per-row scores and a summary to `reports/`.

RAGAS version `0.4.x`. The judge LLM is the Bedrock model set in `BEDROCK_CHAT_MODEL` (app default
`amazon.nova-2-lite-v1:0`, temperature 0), and the embeddings for answer relevancy are the app's local `BAAI/bge-m3`
model. No OpenAI key is used.

Rows with no answer or no retrieved context cannot be judged and are left unscored, not scored as 0. That includes status
`no_evidence`, `needs_clarification` (the agent asked a question instead of answering) and `error`, and chit-chat
replies, which carry no contexts.

## 2. Metrics

All four scores are between 0 and 1; higher is better. The first two need the `reference_answer`; the last two do not.

| Metric | What it measures | How it is calculated |
|---|---|---|
| **context_recall** | Did retrieval bring back everything needed to produce the reference answer? | The judge LLM splits the reference answer into statements and checks whether each one can be attributed to the retrieved contexts. Score = supported statements / all statements. |
| **context_precision** | Are the useful passages ranked at the top, with little noise? | The judge LLM labels each retrieved context, in rank order, as useful or not for reaching the reference answer. Score = mean of precision@k taken at each useful position, so a useful passage at rank 1 counts for more than one at rank 5. |
| **faithfulness** | Is the answer grounded in the retrieved contexts (no hallucination)? | The judge LLM breaks the answer into individual claims and checks each against the contexts. Score = supported claims / all claims. |
| **answer_relevancy** | Does the answer actually address the question? | The judge LLM generates several questions that the answer would respond to; their BGE-M3 embeddings are compared to the original question's embedding (cosine similarity) and averaged. A non-committal answer such as "I cannot find this" scores 0 by design. |

Rough guide: recall and precision judge the **retrieval** side, faithfulness and relevancy judge the **generation**
side.

## 3. Columns used

### Input: `eval_data/golden_data_sample.csv`

| Column | Used for |
|---|---|
| `id` | Row key; also used to join the extra fields below. |
| `question` | Sent to the agent; RAGAS `user_input`. |
| `reference_answer` | RAGAS `reference` (needed by context_recall and context_precision). |
| `category`, `difficulty` | Grouping the results only; not part of any metric. |
| `expected_chunk_ids` | Carried into the output for inspection; not used in scoring. |

### Joined by `id` from `eval_data/golden_data.jsonl`

The sample CSV lacks these, so they are taken from the full golden file:

| Field | Used for |
|---|---|
| `history` | Chat history sent with follow-up questions (e.g. "Who released it and when?" needs the prior turn). |
| `asker_subject`, `asker_groups` | The user and ACL groups the question is asked as, so access-restricted rows are tested correctly. |
| `answerable` | Whether the row should be answerable for that asker. Used only by `--answerable-only`. |

### Produced by the agent and passed to RAGAS

| Agent output | RAGAS field |
|---|---|
| `answer` (final, after output validation) | `response` |
| `contexts` (full text of the passages the agent gathered that went into the final answer prompt) | `retrieved_contexts` |

Output columns written to `reports/ragas_eval_report.csv`: all of the above plus `retrieved_chunk_ids`, `status`,
`error`, and the four metric columns.

## 4. Results

> **These numbers predate the agent.** They were measured on the earlier fixed pipeline (guard, retrieve, rerank, generate,
> validate). The agent plans the question, may search more than once and drops or adds passages, so recall, precision
> and relevancy can move in either direction. Re-run the evaluation (section 6) to get numbers for the current system,
> and compare them with this baseline.

Run on the 38-question golden sample with `--answerable-only`. This leaves out the 7 rows the golden data marks as not
answerable for the asker (4 `unanswerable`, 1 `off_topic`, 2 ACL-blocked), because a correct refusal scores 0 on
answer relevancy and on context precision and would pull the averages down. **31 rows** are scored.

### Overall

| Metric | Score |
|---|---|
| context_recall | **0.905** |
| context_precision | **0.847** |
| faithfulness | **0.963** |
| answer_relevancy | **0.691** |

For reference, averaging all 37 scored rows including the not-answerable ones gives recall 0.840, precision 0.710,
faithfulness 0.958 and relevancy 0.635. One further row (`golden-172`, ACL-blocked) returned `no_evidence`, so it
has no scores.

### By category (answerable rows only)

| Category | Rows | Recall | Precision | Faithfulness | Relevancy |
|---|---|---|---|---|---|
| normal_single_chunk | 16 | 1.000 | 0.948 | 0.959 | 0.817 |
| paraphrased | 2 | 1.000 | 1.000 | 1.000 | 0.804 |
| follow_up | 4 | 1.000 | 1.000 | 0.879 | 0.502 |
| multi_page | 4 | 0.917 | 0.875 | 1.000 | 0.574 |
| multi_section | 2 | 0.700 | 0.292 | 1.000 | 0.845 |
| acl_restricted | 1 | 1.000 | 1.000 | 1.000 | 0.761 |
| confluence_help | 2 | 0.000 | 0.000 | 1.000 | 0.000 |

### By difficulty (answerable rows only)

| Difficulty | Rows | Recall | Precision | Faithfulness | Relevancy |
|---|---|---|---|---|---|
| easy | 13 | 0.923 | 0.910 | 0.934 | 0.731 |
| medium | 12 | 0.917 | 0.826 | 1.000 | 0.690 |
| hard | 6 | 0.844 | 0.750 | 0.952 | 0.606 |

Per-row scores are in `reports/ragas_eval_report.csv`; the summary is in `reports/ragas_eval_report.json`.

## 5. Reading the results

- **Generation is grounded.** Faithfulness is 0.96 overall; the answers stay within the retrieved evidence.
- **Retrieval is strong on direct questions.** Single-chunk and paraphrased questions score about 1.0 on recall and
  0.95 or better on precision.
- **Follow-ups work once history is sent.** Recall and precision are 1.0 on the four follow-up rows. Their
  faithfulness (0.88) and relevancy (0.50) are the weaker side.
- **`multi_section` precision is low (0.29).** The needed chunks are retrieved (recall 0.70) but ranked below
  irrelevant ones. Only 2 rows, so treat it as a lead, not a conclusion.
- **`confluence_help` scores 0.** Both questions ask about Confluence features, but the retrieved chunks all came
  from the Transformers page (`1736941`). The ingested corpus likely does not contain Confluence help content, so
  this looks like a data gap or an over-eager golden row, not a pipeline fault. Check ingestion before drawing
  conclusions.
- **`answer_relevancy` is the lowest score and the noisiest.** It drops whenever the answer is short, hedged or
  partly a refusal, and the judge model is a small one. Compare it across runs rather than reading the absolute value.
- **Small sample.** Most categories have 1 to 4 rows, so a single row moves a category average a lot. The 16-row
  `normal_single_chunk` group is the only reliable one.

## 6. Reproducing

Use the project virtual environment (`conrag`, Python 3.11) from the `Confluence-RAG/` folder. Dependencies
(`ragas>=0.4,<0.5`, `langchain-aws>=1.0`, `pandas`) are in `requirements.txt`. The `.env` needs working AWS/Bedrock,
Pinecone and database settings, and Pinecone must contain the ingested pages.

```
conrag\Scripts\python.exe -m app.ragas_eval --answerable-only      # the run reported above
conrag\Scripts\python.exe -m app.ragas_eval --limit 3              # quick smoke test
conrag\Scripts\python.exe -m app.ragas_eval --reuse reports\ragas_eval_report_answers.json --answerable-only
```

| Option | Meaning |
|---|---|
| `--data` | Golden CSV (default `eval_data/golden_data_sample.csv`). |
| `--golden-jsonl` | Full golden file supplying history, asker and `answerable` (default `eval_data/golden_data.jsonl`). |
| `--answerable-only` | Leave rows marked not answerable out of the summary averages; they still run and stay in the CSV. |
| `--limit N` | Evaluate only the first N rows. |
| `--judge-model` | Bedrock model id for the judge (default `BEDROCK_CHAT_MODEL`). |
| `--workers` | Parallel RAGAS jobs; lower it if Bedrock throttles (default 4). |
| `--reuse` | Re-score a saved answers file without running the pipeline again. |
| `--out` | Output prefix (default `reports/ragas_eval_report`). |

With the agent each question makes several model calls (plan, tool turns, retrieval and answer grading, the final answer), so the RAG step takes noticeably longer and costs more than it did with the fixed pipeline (the 25-minute and 15-minute figures from that run no longer apply). The eval runs the agent with the normal `AGENT_TIMEOUT_SECONDS` (default 40); set `AGENT_TIMEOUT_SECONDS=0` in the environment for a reproducible run that is not cut short by a slow model call, and compare runs only with the same agent settings. The scoring step takes about 15 minutes as before. The script turns OpenTelemetry
export off (`OTEL_SDK_DISABLED=true`) so a missing collector does not flood the console; set the variable to `false`
to keep tracing.
