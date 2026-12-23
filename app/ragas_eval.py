"""End-to-end RAG evaluation with RAGAS.

For every row of the golden CSV (columns: id, category, difficulty, question, expected_chunk_ids, reference_answer)
this script
  1. runs the production agent graph (guard -> plan -> agent/tools loop -> select -> generate -> check_answer ->
     validate) to get the answer and the passages the agent gathered (the "contexts"),
  2. scores the result with RAGAS:
        context_recall      did the retrieved contexts contain what the reference answer says?   (needs reference)
        context_precision   are the relevant contexts ranked at the top?                         (needs reference)
        faithfulness        is every claim in the answer supported by the contexts?
        answer_relevancy    does the answer address the question?   (LLM + embeddings)
  3. writes per-row scores and a summary to reports/.

The judge LLM is the Bedrock chat model from .env (BEDROCK_CHAT_MODEL) and the embeddings for answer_relevancy are
the local BGE-M3 model the app already uses, so no OpenAI key is needed.

Usage (from Confluence-RAG/):
    python -m app.ragas_eval
    python -m app.ragas_eval --data eval_data/golden_data_sample.csv --limit 5
    python -m app.ragas_eval --judge-model us.anthropic.claude-3-5-sonnet-20241022-v2:0
    python -m app.ragas_eval --answerable-only            # averages without unanswerable/off-topic/ACL-blocked rows
    python -m app.ragas_eval --reuse reports/ragas_eval_report_answers.json   # skip the RAG run, only re-score
"""
import argparse
import json
import os
import time
from pathlib import Path

import pandas as pd

# The app traces every call to an OTLP collector (default localhost:4318). For offline evals there is usually no
# collector, which floods the console with export retries, so tracing is switched off unless the caller set it.
os.environ.setdefault('OTEL_SDK_DISABLED', 'true')

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = ROOT / 'eval_data' / 'golden_data_sample.csv'
DEFAULT_JSONL = ROOT / 'eval_data' / 'golden_data.jsonl'
DEFAULT_OUT = ROOT / 'reports' / 'ragas_eval_report'
METRIC_COLS = ['context_recall', 'context_precision', 'faithfulness', 'answer_relevancy']


# --------------------------------------------------------------------------- data

def load_csv(path, limit=None):
    df = pd.read_csv(path, encoding='utf-8-sig').fillna('')
    missing = {'question', 'reference_answer'} - set(df.columns)
    if missing:
        raise ValueError(f'{path} is missing columns: {sorted(missing)}')
    return df.head(limit) if limit else df


def add_golden_context(df, jsonl_path):
    """Join the fields the CSV lacks, by id, from the full golden JSONL: chat history, who is asking (subject and
    ACL groups) and whether the row is answerable for that asker. Rows not found keep safe defaults."""
    meta = {}
    if jsonl_path and Path(jsonl_path).exists():
        for line in Path(jsonl_path).read_text(encoding='utf-8-sig').splitlines():
            if line.strip():
                d = json.loads(line)
                meta[d['id']] = d
    else:
        print(f'WARNING: {jsonl_path} not found; follow-up history and ACL askers are NOT applied.')
    df = df.copy()
    df['history'] = [meta.get(i, {}).get('history') or [] for i in df['id']]
    df['asker_subject'] = [meta.get(i, {}).get('asker_subject') or 'ragas-eval' for i in df['id']]
    df['asker_groups'] = [meta.get(i, {}).get('asker_groups') or ['workspace'] for i in df['id']]
    df['answerable'] = [meta.get(i, {}).get('answerable', True) for i in df['id']]
    missing = [i for i in df['id'] if i not in meta]
    if meta and missing:
        print(f'WARNING: {len(missing)} CSV ids not found in the JSONL (defaults used): {missing[:5]}')
    return df


# --------------------------------------------------------------------------- run the RAG pipeline

def run_rag(df):
    """Run each question through the app's LangGraph agent; return one dict per row."""
    from app.auth import Principal
    from app.graph import run
    import uuid

    rows = []
    for i, r in enumerate(df.to_dict('records'), 1):
        t0 = time.perf_counter()
        # Each row is asked as the user recorded in the golden data, so ACL-restricted rows are tested properly.
        principal = Principal(user_id=uuid.uuid4(), subject=r['asker_subject'], role='member',
                              display_name='ragas-eval', groups=tuple(r['asker_groups']))
        try:
            out = run({'principal': principal, 'question': r['question'], 'history': r['history']})
            contexts = [h['metadata'].get('text', '') for h in out.get('passages', [])]
            chunk_ids = [h['id'] for h in out.get('passages', [])]
            answer, status, error = out.get('answer', ''), out.get('status', 'answered'), ''
        except Exception as e:  # keep going; the row is reported as failed
            contexts, chunk_ids, answer, status, error = [], [], '', 'error', repr(e)
        print(f"[{i}/{len(df)}] {r.get('id', i)} {status} ({time.perf_counter() - t0:.1f}s)", flush=True)
        rows.append({'id': r.get('id', f'row-{i}'), 'category': r.get('category', ''),
                     'difficulty': r.get('difficulty', ''), 'question': r['question'],
                     'reference_answer': r['reference_answer'], 'expected_chunk_ids': r.get('expected_chunk_ids', ''),
                     'history': r['history'], 'asker_subject': r['asker_subject'],
                     'asker_groups': r['asker_groups'], 'answerable': bool(r['answerable']),
                     'retrieved_chunk_ids': chunk_ids, 'answer': answer, 'contexts': contexts,
                     'status': status, 'error': error})
    return rows


# --------------------------------------------------------------------------- RAGAS

def build_judges(judge_model=None):
    """Bedrock LLM judge + local BGE-M3 embeddings, wrapped for RAGAS."""
    from langchain_aws import ChatBedrockConverse
    from langchain_core.embeddings import Embeddings
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper
    from app.config import settings
    from app.models import embed_batch

    s = settings()
    kwargs = dict(model=judge_model or s.bedrock_chat_model, region_name=s.aws_region, temperature=0.0,
                  max_tokens=2048)
    if s.aws_access_key_id and s.aws_secret_access_key:
        kwargs.update(aws_access_key_id=s.aws_access_key_id, aws_secret_access_key=s.aws_secret_access_key)

    def bedrock_finished(result):
        # RAGAS only knows OpenAI/Vertex finish reasons; Bedrock Converse reports 'end_turn' / 'max_tokens'.
        for gens in result.generations:
            for g in gens:
                msg = getattr(g, 'message', None)
                reason = (getattr(msg, 'response_metadata', None) or {}).get('stopReason') \
                    or (g.generation_info or {}).get('stopReason')
                if reason not in (None, 'end_turn', 'stop_sequence'):
                    return False
        return True

    llm = LangchainLLMWrapper(ChatBedrockConverse(**kwargs), is_finished_parser=bedrock_finished)

    class BgeEmbeddings(Embeddings):
        def embed_documents(self, texts):
            return embed_batch(texts)

        def embed_query(self, text):
            return embed_batch([text])[0]

    return llm, LangchainEmbeddingsWrapper(BgeEmbeddings())


def score(rows, judge_model=None, max_workers=4):
    from ragas import EvaluationDataset, RunConfig, evaluate
    from ragas.metrics import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness

    llm, emb = build_judges(judge_model)
    # Rows with no answer/contexts (errors, "no evidence") can't be judged meaningfully; score them as 0 below.
    ok = [r for r in rows if r['status'] == 'answered' and r['contexts']]
    if not ok:
        raise RuntimeError('No row produced an answer with retrieved contexts; nothing to score.')

    ds = EvaluationDataset.from_list([{'user_input': r['question'], 'retrieved_contexts': r['contexts'],
                                       'response': r['answer'], 'reference': r['reference_answer']} for r in ok])
    result = evaluate(ds, metrics=[ContextRecall(), ContextPrecision(), Faithfulness(), AnswerRelevancy()],
                      llm=llm, embeddings=emb, run_config=RunConfig(max_workers=max_workers, timeout=180),
                      raise_exceptions=False)
    scores = result.to_pandas()
    by_id = {r['id']: scores.iloc[i] for i, r in enumerate(ok)}
    for r in rows:
        s = by_id.get(r['id'])
        for m in METRIC_COLS:
            r[m] = None if s is None or m not in s or pd.isna(s[m]) else float(s[m])
    return rows


# --------------------------------------------------------------------------- reporting

def summarize(rows, answerable_only=False):
    """With answerable_only, rows the golden data marks as not answerable for the asker (unanswerable, off-topic,
    ACL-blocked) are left out of every average: a correct refusal scores 0 on answer_relevancy by design."""
    all_rows = rows
    if answerable_only:
        rows = [r for r in rows if r.get('answerable', True)]
    df = pd.DataFrame(rows)
    out = {'answerable_only': answerable_only, 'n_rows_total': len(all_rows),
           'n_excluded_unanswerable': len(all_rows) - len(rows), 'n_rows': len(df), 'n_scored': int(df[METRIC_COLS[0]].notna().sum()),
           'n_not_answered': int((df['status'] != 'answered').sum()),
           'overall': {m: round(float(df[m].mean()), 4) for m in METRIC_COLS if df[m].notna().any()}}
    for key in ('category', 'difficulty'):
        if df[key].ne('').any():
            out[f'by_{key}'] = {k: {m: round(float(g[m].mean()), 4) for m in METRIC_COLS if g[m].notna().any()}
                                for k, g in df.groupby(key)}
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--data', default=str(DEFAULT_DATA), help='golden CSV (default: eval_data/golden_data_sample.csv)')
    ap.add_argument('--out', default=str(DEFAULT_OUT), help='output prefix (writes .csv, .json, _answers.json)')
    ap.add_argument('--golden-jsonl', default=str(DEFAULT_JSONL),
                    help='full golden file supplying chat history, asker and answerable flag (default: '
                         'eval_data/golden_data.jsonl)')
    ap.add_argument('--answerable-only', action='store_true',
                    help='leave rows the golden data marks as not answerable (unanswerable, off_topic, ACL-blocked) '
                         'out of the summary averages; they are still run and kept in the CSV')
    ap.add_argument('--limit', type=int, help='only evaluate the first N rows')
    ap.add_argument('--judge-model', help='Bedrock model id for the RAGAS judge (default: BEDROCK_CHAT_MODEL)')
    ap.add_argument('--workers', type=int, default=4, help='parallel RAGAS jobs (lower if Bedrock throttles)')
    ap.add_argument('--reuse', help='answers json from a previous run; skips running the RAG pipeline')
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if args.reuse:
        rows = json.loads(Path(args.reuse).read_text(encoding='utf-8'))
    else:
        rows = run_rag(add_golden_context(load_csv(args.data, args.limit), args.golden_jsonl))
        Path(f'{out}_answers.json').write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding='utf-8')
        # Same data as a CSV, written before scoring so responses are kept even if RAGAS/Bedrock fails.
        # List columns are stored as JSON strings.
        pd.DataFrame([{**r, 'retrieved_chunk_ids': json.dumps(r['retrieved_chunk_ids']),
                       'contexts': json.dumps(r['contexts'], ensure_ascii=False),
                       'history': json.dumps(r['history'], ensure_ascii=False),
                       'asker_groups': json.dumps(r['asker_groups'])} for r in rows]
                     ).to_csv(f'{out}_answers.csv', index=False, encoding='utf-8-sig')

    rows = score(rows, args.judge_model, args.workers)
    pd.DataFrame(rows).to_csv(f'{out}.csv', index=False, encoding='utf-8-sig')
    summary = summarize(rows, args.answerable_only)
    Path(f'{out}.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps(summary, indent=2))
    print(f'\nWrote {out}.csv, {out}.json, {out}_answers.json')


if __name__ == '__main__':
    main()
