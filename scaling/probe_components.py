"""Concurrency probes for each dependency of /api/chat, up to 40 concurrent callers.

Nothing here writes to Postgres or Pinecone: DB probes are SELECTs, Pinecone probes are queries, Bedrock probes are
tiny Converse calls (a few hundred tokens each), and the BGE probes run locally on this machine's CPU.

Run from the project root (Confluence-RAG):
    conrag\\Scripts\\python.exe -m scaling.probe_components --only db,bedrock,pinecone
    conrag\\Scripts\\python.exe -m scaling.probe_components --only bge
Results are merged into scaling/results/probes.json.
"""
import argparse
import json
import logging
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.getLogger('opentelemetry').setLevel(logging.CRITICAL)

from app.config import settings  # noqa: E402

OUT = Path(__file__).parent / 'results' / 'probes.json'
STAGES = (1, 10, 20, 40)


def pct(sorted_vals, p):
    return sorted_vals[min(len(sorted_vals) - 1, int(round(p / 100 * (len(sorted_vals) - 1))))]


def summary(vals_s):
    if not vals_s:
        return {'n': 0}
    v = sorted(x * 1000 for x in vals_s)
    return {'n': len(v), 'min_ms': round(v[0]), 'p50_ms': round(pct(v, 50)), 'p95_ms': round(pct(v, 95)),
            'max_ms': round(v[-1]), 'mean_ms': round(statistics.mean(v))}


def closed_loop(fn, concurrency, total_calls):
    """`concurrency` threads keep calling fn() until total_calls were made. Returns (latencies, errors, wall_s)."""
    lock, state = threading.Lock(), {'left': total_calls}
    lat, errs = [], []

    def worker():
        while True:
            with lock:
                if state['left'] <= 0:
                    return
                state['left'] -= 1
            t0 = time.perf_counter()
            try:
                fn()
                lat.append(time.perf_counter() - t0)
            except Exception as exc:
                errs.append(f'{type(exc).__name__}: {str(exc)[:120]}')

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        for f in [ex.submit(worker) for _ in range(concurrency)]:
            f.result()
    return lat, errs, time.perf_counter() - t0


def stage_row(c, lat, errs, wall, extra=None):
    row = {'concurrency': c, 'ok': len(lat), 'errors': len(errs), 'wall_s': round(wall, 1),
           'throughput_per_s': round(len(lat) / wall, 2) if wall else 0, **summary(lat)}
    if errs:
        kinds = {}
        for e in errs:
            kinds[e.split(':')[0]] = kinds.get(e.split(':')[0], 0) + 1
        row['error_kinds'] = kinds
    if extra:
        row.update(extra)
    print('  ', json.dumps(row), flush=True)
    return row


# ------------------------------------------------------------------------------------------------ database
def probe_db():
    """Pool is min 1 / max 5 (app/db.py). One 'question' = 6 short read transactions, like ensure_conversation,
    history (2 queries), the Pinecone ingested-filter, save_turn and save_trace in the chat path."""
    from app.db import close_pool, get_pool, get_connection
    pool = get_pool()
    rows = []

    def one_question():
        for _ in range(6):
            with get_connection() as conn:
                conn.execute("SELECT document_id::text FROM rag.documents WHERE status='ingested' LIMIT 20").fetchall()

    # round trip to RDS from this machine (the AWS app server is in-region, so expect much lower there)
    rtt = []
    for _ in range(15):
        t0 = time.perf_counter()
        with get_connection() as conn:
            conn.execute('SELECT 1').fetchone()
        rtt.append(time.perf_counter() - t0)
    out = {'pool_max_size': pool.max_size, 'single_query_rtt': summary(rtt), 'stages': []}
    for c in STAGES:
        before = pool.get_stats()
        lat, errs, wall = closed_loop(one_question, c, c * 5)
        after = pool.get_stats()
        waited = after.get('requests_waited', 0) - before.get('requests_waited', 0)
        extra = {'pool_checkouts': after.get('requests_num', 0) - before.get('requests_num', 0),
                 'checkouts_that_queued': after.get('requests_queued', 0) - before.get('requests_queued', 0),
                 'pool_wait_ms_total': after.get('requests_wait_ms', 0) - before.get('requests_wait_ms', 0),
                 'pool_timeouts': after.get('requests_errors', 0) - before.get('requests_errors', 0)}
        out['stages'].append(stage_row(c, lat, errs, wall, extra))
    close_pool()
    return out


# ------------------------------------------------------------------------------------------------ bedrock
def probe_bedrock():
    """Raw (no retries) Converse calls with the planner/grader-sized prompt, to see real throttling at each level."""
    import boto3
    from botocore.config import Config
    s = settings()
    model = s.bedrock_grader_model or s.bedrock_chat_model
    kw = {'region_name': s.aws_region,
          'config': Config(retries={'max_attempts': 1, 'mode': 'standard'}, connect_timeout=5, read_timeout=60,
                           max_pool_connections=64)}
    if s.aws_access_key_id:
        kw.update(aws_access_key_id=s.aws_access_key_id, aws_secret_access_key=s.aws_secret_access_key)
    cli = boto3.client('bedrock-runtime', **kw)
    filler = ('Employees may request remote work after three months. Managers approve requests in the HR portal and '
              'record the agreed days. Equipment is shipped within five working days. ') * 22   # about 1,000 tokens
    throttles = {'n': 0}

    def call():
        try:
            cli.converse(modelId=model, system=[{'text': 'Reply with JSON only: {"grounded": true}.'}],
                         messages=[{'role': 'user', 'content': [{'text': f'EVIDENCE:\n{filler}\nIs the draft grounded?'}]}],
                         inferenceConfig={'maxTokens': 40, 'temperature': 0})
        except Exception as exc:
            if 'Throttl' in type(exc).__name__ or 'Throttl' in str(exc):
                throttles['n'] += 1
            raise

    out = {'model': model, 'stages': []}
    for c in STAGES:
        throttles['n'] = 0
        lat, errs, wall = closed_loop(call, c, max(c * 3, 6))
        out['stages'].append(stage_row(c, lat, errs, wall, {'throttled': throttles['n']}))
    return out


# ------------------------------------------------------------------------------------------------ pinecone
def probe_pinecone():
    """The same query the app makes (top_k = reranker_candidates * 3 with the ACL filter); read-only."""
    from app.vector import index, namespace
    s = settings()
    idx = index()
    rnd = random.Random(7)
    ns, acl = namespace('default'), {'$or': [{'allowed_groups': {'$in': ['workspace']}}, {'owner_sub': {'$eq': 'probe'}}]}

    def call():
        v = [rnd.uniform(-1, 1) for _ in range(s.bge_embedding_model_dimension)]
        idx.query(vector=v, top_k=s.reranker_candidates * 3, include_metadata=True, namespace=ns, filter=acl)

    out = {'top_k': s.reranker_candidates * 3, 'stages': []}
    for c in STAGES:
        lat, errs, wall = closed_loop(call, c, max(c * 3, 6))
        out['stages'].append(stage_row(c, lat, errs, wall))
    return out


# ------------------------------------------------------------------------------------------------ BGE (local CPU)
def probe_bge(rerank_budget_s):
    """Embed one query and rerank 30 real chunks (the app's search_confluence step) on this machine's CPU."""
    import os
    import torch
    from app.db import close_pool, get_connection
    from app.models import _embedder, _reranker, embed, rerank
    s = settings()
    with get_connection() as conn:
        texts = [r['content'] for r in conn.execute(
            "SELECT content FROM rag.chunks WHERE length(content) > 200 ORDER BY chunk_id LIMIT %s",
            (s.reranker_candidates,)).fetchall()]
    close_pool()
    hits = [{'id': f'c{i}', 'score': 0.5, 'metadata': {'text': t}} for i, t in enumerate(texts)]
    query = 'What is the process for requesting remote work and who approves it?'
    out = {'cpu_count': os.cpu_count(), 'torch_threads': torch.get_num_threads(), 'candidates': len(hits),
           'mean_chunk_chars': round(statistics.mean(len(t) for t in texts)) if texts else 0}
    t0 = time.perf_counter(); _embedder(); _reranker(); out['model_load_s'] = round(time.perf_counter() - t0, 1)
    embed('warmup'); rerank(query, [dict(h, metadata=dict(h['metadata'])) for h in hits[:4]], 2)   # warm both models
    print('   models loaded', json.dumps(out), flush=True)

    # single caller: wall time and process CPU time per operation (CPU-seconds is what limits capacity)
    def timed(fn, n):
        w, c = [], []
        for _ in range(n):
            t, p = time.perf_counter(), time.process_time()
            fn()
            w.append(time.perf_counter() - t); c.append(time.process_time() - p)
        return statistics.mean(w), statistics.mean(c)
    ew, ec = timed(lambda: embed(query), 5)
    out['embed_single'] = {'wall_s': round(ew, 3), 'cpu_s': round(ec, 3)}
    rw, rc = timed(lambda: rerank(query, [dict(h, metadata=dict(h['metadata'])) for h in hits], 5), 2)
    out['rerank_single'] = {'wall_s': round(rw, 2), 'cpu_s': round(rc, 2)}
    print('   single caller', json.dumps({k: out[k] for k in ('embed_single', 'rerank_single')}), flush=True)

    out['embed_stages'], out['rerank_stages'] = [], []
    for c in (1, 2, 4, 8, 16, 40):
        lat, errs, wall = closed_loop(lambda: embed(query), c, max(c * 2, 4))
        out['embed_stages'].append(stage_row(c, lat, errs, wall))
    for c in (1, 2, 4, 8):
        if out['rerank_stages'] and out['rerank_stages'][-1]['wall_s'] > rerank_budget_s:
            print(f'   skipping rerank concurrency {c}: previous stage used {out["rerank_stages"][-1]["wall_s"]}s', flush=True)
            break
        lat, errs, wall = closed_loop(lambda: rerank(query, [dict(h, metadata=dict(h['metadata'])) for h in hits], 5), c, c)
        out['rerank_stages'].append(stage_row(c, lat, errs, wall))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='db,bedrock,pinecone,bge')
    ap.add_argument('--rerank-budget-s', type=float, default=240, help='stop raising rerank concurrency once a stage takes longer')
    args = ap.parse_args()
    OUT.parent.mkdir(exist_ok=True)
    res = json.loads(OUT.read_text()) if OUT.exists() else {}
    fns = {'db': probe_db, 'bedrock': probe_bedrock, 'pinecone': probe_pinecone,
           'bge': lambda: probe_bge(args.rerank_budget_s)}
    for name in [x.strip() for x in args.only.split(',') if x.strip()]:
        print(f'== {name}', flush=True)
        try:
            res[name] = fns[name]()
        except Exception as exc:
            res[name] = {'failed': f'{type(exc).__name__}: {exc}'}
            print('   FAILED', res[name], flush=True)
        res['measured_on'] = {'note': 'client machine, not the AWS server', 'time': time.strftime('%Y-%m-%d %H:%M:%S')}
        OUT.write_text(json.dumps(res, indent=2, default=str))


if __name__ == '__main__':
    main()
