"""Experiment runner: sweep retrieval settings (no LLM, no reranker, no re-ingest) and compare them in one table.

Every config is scored with app.metrics.retrieval_eval_metrics.retrieval_eval_metrics. Pinecone is queried once per
distinct query (at the largest `fetch` of any config) and embeddings are cached, so extra configs are nearly free.

Sweepable settings (config keys):
    k                  cut-off for recall@k / precision@k                         (default 5)
    min_relevance      vector score floor, null = off                             (default: settings().min_relevance)
    fetch              candidates fetched before threshold / cap / MMR            (default 10)
    query_strategy     how the query is built from question + history:
                         question_only          bare question
                         last_user_followup     previous user turn + "\\nFollow-up: " + question  (the old linear pipeline; the agent planner now rewrites follow-ups)
                         last_user_plain        previous user turn + "\\n" + question
                         last2_user_followup    previous two user turns + "\\nFollow-up: " + question
                         last_user_answer       previous user turn + start of previous assistant answer + question
    clean_query        lowercase, strip punctuation and filler words              (default false)
    per_doc_cap        max chunks per page in the ranked list, null = off         (default null)
    mmr_lambda         MMR diversity, 1.0 = pure relevance, lower = more diverse, null = off  (default null)
    rerank             true = apply the cross-encoder reranker (BAAI/bge-reranker-v2-m3) to the candidates and keep
                       the top k, as the app does when reranker_enabled                          (default false)
    rerank_candidates  how many vector hits go into the reranker (production: 30)               (default 30)
    rerank_min_score   drop reranked chunks scoring below this, 0-1 (production: reranker_min_score)

Pipeline per config: top `fetch` hits -> min_relevance filter -> [reranker on the first rerank_candidates] ->
per_doc_cap -> MMR -> top k. With rerank=false the reranker is never loaded or called.

Usage (from Confluence-RAG/):
    python -m app.metrics.retrieval_experiments                     # built-in one-at-a-time sweeps around the baseline
    python -m app.metrics.retrieval_experiments --config exp.json   # your own sweeps
    python -m app.metrics.retrieval_experiments --mode full --config exp.json   # full cross product of the grid
    python -m app.metrics.retrieval_experiments --no-rerank         # skip the reranker configs (vector-only sweep)

exp.json:
    {"base":   {"k": 5, "fetch": 10},
     "sweeps": {"min_relevance": [null, 0.2, 0.3], "query_strategy": ["question_only", "last2_user_followup"]},
     "extra":  [{"name": "tight", "k": 3, "min_relevance": 0.35, "per_doc_cap": 2},
                {"name": "rerank 30->5", "rerank": true, "rerank_candidates": 30}]}
    "sweeps" are varied one at a time against "base" (mode oat) or crossed (mode full); "extra" are explicit configs.
"""
import argparse
import itertools
import json
import re
import sys
from pathlib import Path
from typing import Callable, Optional

try:
    from app.metrics.retrieval_eval_metrics import (build_query, load_golden_data, retrieval_eval_metrics)
except ImportError:                                           # run as a plain script
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.metrics.retrieval_eval_metrics import (build_query, load_golden_data, retrieval_eval_metrics)

__all__ = ['run_experiments', 'expand_configs', 'make_query', 'mmr_rerank', 'DEFAULT_SWEEPS', 'DEFAULT_EXTRA']

STRATEGIES = ('question_only', 'last_user_followup', 'last_user_plain', 'last2_user_followup', 'last_user_answer')

DEFAULT_SWEEPS = {
    'k': [3, 5, 8, 10],
    'min_relevance': [None, 0.2, 0.3, 0.4],
    'fetch': [5, 10, 20, 30],
    'query_strategy': list(STRATEGIES),
    'clean_query': [True],
    'per_doc_cap': [1, 2, 3],
    'mmr_lambda': [0.5, 0.7, 0.9],
}

# Reranker configs (compared against the vector-only rows). `rerank_candidates` only matters together with rerank=True,
# so these are explicit configs instead of an independent sweep.
DEFAULT_EXTRA = [
    {'name': 'rerank 10->k', 'rerank': True, 'rerank_candidates': 10},
    {'name': 'rerank 20->k', 'rerank': True, 'rerank_candidates': 20},
    {'name': 'rerank 30->k (production)', 'rerank': True, 'rerank_candidates': 30},
    {'name': 'rerank 50->k', 'rerank': True, 'rerank_candidates': 50},
    {'name': 'rerank 30->k, min_relevance off', 'rerank': True, 'rerank_candidates': 30, 'min_relevance': None},
    {'name': 'rerank 30->k, last_user_answer', 'rerank': True, 'rerank_candidates': 30, 'query_strategy': 'last_user_answer'},
    {'name': 'rerank 30->k, k=3', 'rerank': True, 'rerank_candidates': 30, 'k': 3},
    {'name': 'rerank 30->k, k=8', 'rerank': True, 'rerank_candidates': 30, 'k': 8},
]

_FILLER = {'a', 'an', 'the', 'is', 'are', 'was', 'were', 'be', 'been', 'do', 'does', 'did', 'of', 'to', 'in', 'on',
           'for', 'and', 'or', 'me', 'please', 'can', 'could', 'you', 'tell', 'what', 'which', 'who', 'how', 'its', 'it'}


# --------------------------------------------------------------------------- query building

def _clean(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9_#\-']+", text.lower())
    kept = [w for w in words if w not in _FILLER]
    return ' '.join(kept or words)


def make_query(question: str, history: list, strategy: str = 'last_user_followup', clean: bool = False) -> str:
    users = [m['content'] for m in history if m.get('role') == 'user']
    assistants = [m['content'] for m in history if m.get('role') == 'assistant']
    if strategy == 'question_only' or not users:
        q = question
    elif strategy == 'last_user_followup':
        q = build_query(question, history)                    # identical to production
    elif strategy == 'last_user_plain':
        q = users[-1] + '\n' + question
    elif strategy == 'last2_user_followup':
        q = '\n'.join(users[-2:]) + '\nFollow-up: ' + question
    elif strategy == 'last_user_answer':
        q = users[-1] + '\n' + (assistants[-1][:200] + '\n' if assistants else '') + question
    else:
        raise ValueError(f'Unknown query_strategy {strategy!r}; use one of {STRATEGIES}')
    return _clean(q) if clean else q


# --------------------------------------------------------------------------- post-processing of a ranked list

def _page(chunk_id: str) -> str:
    return str(chunk_id).split('#', 1)[0]


def apply_per_doc_cap(hits: list, cap: Optional[int]) -> list:
    if not cap:
        return hits
    seen, out = {}, []
    for h in hits:
        p = h['metadata'].get('document_id') or _page(h['id'])
        if seen.get(p, 0) < cap:
            out.append(h)
            seen[p] = seen.get(p, 0) + 1
    return out


def mmr_rerank(hits: list, query_vec, chunk_vecs: dict, lam: float) -> list:
    """Maximal Marginal Relevance ordering. Not a model reranker: it only trades similarity against redundancy
    using the same embeddings (score = lam * sim(query, chunk) - (1 - lam) * max sim(chunk, already picked))."""
    import numpy as np
    if not hits or lam is None or lam >= 1.0:
        return hits
    q = np.asarray(query_vec, dtype=float)
    vecs = {h['id']: np.asarray(chunk_vecs[h['id']], dtype=float) for h in hits}
    norm = lambda v: v / (np.linalg.norm(v) or 1.0)
    q = norm(q)
    vecs = {k: norm(v) for k, v in vecs.items()}
    remaining, picked = list(hits), []
    while remaining:
        def mmr(h):
            rel = float(q @ vecs[h['id']])
            red = max((float(vecs[h['id']] @ vecs[p['id']]) for p in picked), default=0.0)
            return lam * rel - (1 - lam) * red
        best = max(remaining, key=mmr)
        picked.append(best)
        remaining.remove(best)
    return picked


# --------------------------------------------------------------------------- configs

def _baseline(min_relevance, rerank_min_score=0.0) -> dict:
    return {'k': 5, 'min_relevance': min_relevance, 'fetch': 10, 'query_strategy': 'last_user_followup',
            'clean_query': False, 'per_doc_cap': None, 'mmr_lambda': None,
            'rerank': False, 'rerank_candidates': 30, 'rerank_min_score': rerank_min_score}


def _label(cfg: dict, base: dict) -> str:
    diff = [f'{k}={cfg[k]}' for k in base if cfg.get(k) != base[k]]
    return ', '.join(diff) or 'baseline'


def expand_configs(spec: Optional[dict], default_min_relevance: Optional[float], mode: str = 'oat',
                   rerank_min_score: float = 0.0, include_rerank: bool = True) -> list:
    """Turn the experiment spec into a list of full configs: [{'name': ..., <all settings>}], baseline first.

    include_rerank=False drops every config that has rerank=true (vector-only sweep)."""
    spec = spec or {'sweeps': DEFAULT_SWEEPS, 'extra': DEFAULT_EXTRA}
    base = {**_baseline(default_min_relevance, rerank_min_score), **(spec.get('base') or {})}
    unknown = set(base) - set(_baseline(None))
    if unknown:
        raise ValueError(f'Unknown setting(s) {sorted(unknown)}; valid: {sorted(_baseline(None))}')
    configs = [{**base, 'name': 'baseline'}]
    sweeps = spec.get('sweeps') or {}
    bad = set(sweeps) - set(base)
    if bad:
        raise ValueError(f'Unknown sweep setting(s) {sorted(bad)}; valid: {sorted(base)}')
    if mode == 'full':
        keys = list(sweeps)
        for combo in itertools.product(*(sweeps[k] for k in keys)):
            cfg = {**base, **dict(zip(keys, combo))}
            configs.append({**cfg, 'name': _label(cfg, base)})
    else:
        for key, values in sweeps.items():
            for v in values:
                cfg = {**base, key: v}
                configs.append({**cfg, 'name': _label(cfg, base)})
    for ex in spec.get('extra') or []:
        cfg = {**base, **{k: v for k, v in ex.items() if k != 'name'}}
        configs.append({**cfg, 'name': ex.get('name') or _label(cfg, base)})
    ref = _baseline(default_min_relevance, rerank_min_score)
    for c in configs:
        if not c['rerank']:                                   # reranker settings are inert without rerank=true
            c['rerank_candidates'], c['rerank_min_score'] = ref['rerank_candidates'], ref['rerank_min_score']
    if not include_rerank:
        configs = [c for c in configs if not c['rerank']]
    seen, out = set(), []                                     # drop duplicates (e.g. a sweep value equal to the baseline)
    for c in configs:
        key = json.dumps({k: v for k, v in c.items() if k != 'name'}, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(c)
    for c in out:
        if c['query_strategy'] not in STRATEGIES:
            raise ValueError(f"Unknown query_strategy {c['query_strategy']!r}; use one of {STRATEGIES}")
        if c['fetch'] < c['k']:
            c['fetch'] = c['k']                               # cannot return k chunks from fewer candidates
        if c['rerank']:
            c['fetch'] = max(c['fetch'], c['rerank_candidates'])   # the reranker needs its whole candidate pool
    return out


# --------------------------------------------------------------------------- running

def _rerank_hits(query: str, hits: list, cfg: dict, rerank_fn: Callable, cache: dict) -> list:
    """Production order: min_relevance filter on the first rerank_candidates hits, cross-encoder score, sort, drop
    chunks below rerank_min_score. Cross-encoder scores are independent per (query, chunk), so they are cached once
    and reused by every config that reranks the same query."""
    if rerank_fn is None:
        raise RuntimeError('A config has rerank=true but no rerank_fn was given')
    floor = cfg['min_relevance']
    cands = [h for h in hits[:cfg['rerank_candidates']] if floor is None or h['score'] >= floor]
    store = cache['rerank'].setdefault(query, {})
    missing = [h for h in cands if h['id'] not in store]
    if missing:
        for h, sc in zip(missing, rerank_fn(query, missing)):
            store[h['id']] = float(sc)
        cache['rerank_calls'] = cache.get('rerank_calls', 0) + 1
        if cache['rerank_calls'] % 25 == 0:
            print(f'  reranked {cache["rerank_calls"]} query batches', flush=True)
    out = [{**h, 'rerank_score': store[h['id']]} for h in cands]
    out.sort(key=lambda h: h['rerank_score'], reverse=True)
    return [h for h in out if h['rerank_score'] >= cfg['rerank_min_score']]


def _make_retriever(cfg: dict, search_fn: Callable, embed_fn: Callable, chunk_embed_fn: Callable, cache: dict,
                    rerank_fn: Optional[Callable] = None) -> Callable:
    """retrieve_fn(row, use_history) for one config. use_history=False is the bare-question comparison."""
    def retrieve(row: dict, use_history: bool = True) -> list:
        strategy = cfg['query_strategy'] if use_history else 'question_only'
        query = make_query(row['question'], row['history'], strategy, cfg['clean_query'])
        key = (query, row['subject'], tuple(row['groups']))
        if key not in cache['search']:
            cache['search'][key] = search_fn(row, query, cache['max_fetch'])
        hits = cache['search'][key][:cfg['fetch']]            # prefix of a larger fetch == a smaller fetch
        if cfg['rerank']:
            hits = _rerank_hits(query, hits, cfg, rerank_fn, cache)
        hits = apply_per_doc_cap(hits, cfg['per_doc_cap'])
        lam = cfg['mmr_lambda']
        if lam is not None and lam < 1.0 and len(hits) > 1:
            floor = cfg['min_relevance']
            head = [h for h in hits if floor is None or h['score'] >= floor]    # only diversify what would be kept
            tail = [h for h in hits if h not in head]
            if len(head) > 1:
                qv = cache['qvec'].setdefault(query, embed_fn(query))
                vecs = chunk_embed_fn(head)
                hits = mmr_rerank(head, qv, vecs, lam) + tail
        return hits
    return retrieve


def run_experiments(data, configs: list, search_fn: Callable, embed_fn: Callable, chunk_embed_fn: Callable,
                    progress: Optional[Callable] = None, prefetch: Optional[Callable] = None,
                    rerank_fn: Optional[Callable] = None) -> list:
    """Score every config. Returns [{'config': cfg, 'metrics': <retrieval_eval_metrics dict>}].

    search_fn(row, query, fetch) -> hits [{'id','score','metadata'}] best first (ACL-filtered)
    embed_fn(query) -> vector;  chunk_embed_fn(hits) -> {chunk_id: vector}   (only used when mmr_lambda is set)
    prefetch(jobs, fetch) -> {key: hits}  optional bulk loader; jobs = {(query, subject, groups): row}
    rerank_fn(query, hits) -> [score 0-1 per hit]   only needed for configs with rerank=true
    """
    rows = load_golden_data(data)
    cache = {'search': {}, 'qvec': {}, 'rerank': {}, 'max_fetch': max(max(c['fetch'], c['k']) for c in configs)}
    if prefetch:                                              # fill the search cache up front, in parallel
        jobs = {}
        for cfg in configs:
            for row in rows:
                for use_history in ((True, False) if row['history'] else (True,)):
                    strategy = cfg['query_strategy'] if use_history else 'question_only'
                    q = make_query(row['question'], row['history'], strategy, cfg['clean_query'])
                    jobs.setdefault((q, row['subject'], tuple(row['groups'])), row)
        cache['search'].update(prefetch(jobs, cache['max_fetch']))
    results = []
    for i, cfg in enumerate(configs, 1):
        if progress:
            progress(i, len(configs), cfg['name'])
        m = retrieval_eval_metrics(_rows_as_input(rows), _make_retriever(cfg, search_fn, embed_fn, chunk_embed_fn, cache, rerank_fn),
                                   k=cfg['k'], min_relevance=cfg['min_relevance'], max_failures=0)
        results.append({'config': cfg, 'metrics': m})
    return results


def _rows_as_input(rows: list) -> list:
    """Normalised rows back into the raw shape load_golden_data accepts (so the data file is parsed only once)."""
    return [{'id': r['id'], 'category': r['category'], 'difficulty': r['difficulty'], 'question': r['question'],
             'history': r['history'], 'asker_subject': r['subject'], 'asker_groups': r['groups'],
             'answerable': r['answerable'], 'evidence_groups': [sorted(g) for g in r['evidence_groups']],
             'expected_page_ids': sorted(r['expected_page_ids']), 'forbidden_chunk_ids': sorted(r['forbidden_ids'])}
            for r in rows]


# --------------------------------------------------------------------------- comparison report

COLUMNS = [  # (header, getter, higher_is_better)
    ('Recall@k', lambda m: m['overall']['recall_at_k'], True),
    ('Hit rate', lambda m: m['overall']['hit_rate_at_k'], True),
    ('Precision@k', lambda m: m['overall']['precision_at_k'], True),
    ('Ctx precision', lambda m: m['overall']['context_precision'], True),
    ('MRR', lambda m: m['overall']['mrr'], True),
    ('Follow-up recall', lambda m: m['follow_up']['context_recall_at_k'], True),
    ('ACL leak', lambda m: m['extras']['acl_leak_rate'], False),
    ('No-evid. pass', lambda m: m['extras']['unanswerable_passthrough_rate'], False),
    ('Top-1 (ans.)', lambda m: m['score_distribution']['top1_answerable']['mean'], None),
    ('Top-1 (unans.)', lambda m: m['score_distribution']['top1_unanswerable']['mean'], None),
]


def render_comparison(results: list, data_name: str = '') -> str:
    base = results[0]['metrics']
    best = {}
    for h, get, hib in COLUMNS:
        vals = [get(r['metrics']) for r in results if get(r['metrics']) is not None]
        best[h] = (max(vals) if hib else min(vals)) if vals and hib is not None else None

    def cell(h, get, r):
        v = get(r['metrics'])
        if v is None:
            return 'n/a'
        txt = f'{v * 100:.1f}%' if h != 'MRR' and not h.startswith('Top-1') else f'{v:.3f}'
        if r is not results[0]:
            b = get(base)
            if b is not None and abs(v - b) > 1e-9:
                d = (v - b) * (100 if h != 'MRR' and not h.startswith('Top-1') else 1)
                txt += f' ({d:+.1f})' if h != 'MRR' and not h.startswith('Top-1') else f' ({d:+.3f})'
        return f'**{txt}**' if best[h] is not None and abs(v - best[h]) < 1e-9 else txt

    n = base['n_evaluated']
    L = ['# Retrieval experiment comparison (reranker not used)', '',
         f'- Data: `{data_name}` - {n} rows evaluated ({base["n_answerable"]} answerable, {base["n_unanswerable"]} unanswerable)',
         '- Deltas are against the baseline row (percentage points; MRR and scores absolute). **Bold** = best in column.',
         '- For ACL leak and no-evidence pass-through, lower is better. Check them before accepting a recall gain.', '',
         '| Config | k | min_rel | fetch | ' + ' | '.join(h for h, _, _ in COLUMNS) + ' |',
         '|---|---|---|---|' + '---|' * len(COLUMNS)]
    for r in results:
        c = r['config']
        L.append(f'| {c["name"]} | {c["k"]} | {"off" if c["min_relevance"] is None else c["min_relevance"]} | {c["fetch"]} | '
                 + ' | '.join(cell(h, g, r) for h, g, _ in COLUMNS) + ' |')
    L += ['', '## Config details', '', '| Config | query_strategy | clean_query | per_doc_cap | mmr_lambda | rerank | candidates | rerank_min_score | errors |', '|---|---|---|---|---|---|---|---|---|']
    for r in results:
        c = r['config']
        L.append(f'| {c["name"]} | {c["query_strategy"]} | {c["clean_query"]} | {c["per_doc_cap"]} | {c["mmr_lambda"]} | '
                 f'{c["rerank"]} | {c["rerank_candidates"] if c["rerank"] else "-"} | '
                 f'{c["rerank_min_score"] if c["rerank"] else "-"} | {r["metrics"]["n_errors"]} |')
    return '\n'.join(L) + '\n'


# --------------------------------------------------------------------------- production wiring + CLI

def _production_fns():
    from app.models import embed, embed_batch
    from app.vector import search
    from worker.ingest import DEFAULT_TENANT
    chunk_cache = {}

    def search_fn(row, query, fetch):
        return search(DEFAULT_TENANT, embed(query), row['groups'], row['subject'], limit=fetch)

    def chunk_embed_fn(hits):
        missing = [h for h in hits if h['id'] not in chunk_cache]
        if missing:
            for h, v in zip(missing, embed_batch([h['metadata'].get('text', '') for h in missing])):
                chunk_cache[h['id']] = v
        return {h['id']: chunk_cache[h['id']] for h in hits}

    def prefetch(jobs, fetch, workers=8):
        """Batch-embed every distinct query, then run the Pinecone + Postgres searches in a thread pool."""
        from concurrent.futures import ThreadPoolExecutor
        keys = list(jobs)
        print(f'Prefetching {len(keys)} distinct queries (fetch={fetch}) ...', flush=True)
        vecs = {}
        for i in range(0, len(keys), 32):
            chunk = keys[i:i + 32]
            for key, v in zip(chunk, embed_batch([k[0] for k in chunk])):
                vecs[key] = v
            print(f'  embedded {min(i + 32, len(keys))}/{len(keys)}', flush=True)

        def one(key):
            row = jobs[key]
            for attempt in range(3):
                try:
                    return key, search(DEFAULT_TENANT, vecs[key], row['groups'], row['subject'], limit=fetch)
                except Exception as exc:
                    if attempt == 2:
                        raise
                    print(f'  retry after {type(exc).__name__}', flush=True)

        out = {}
        with ThreadPoolExecutor(workers) as pool:
            for n, (key, hits) in enumerate(pool.map(one, keys), 1):
                out[key] = hits
                if n % 25 == 0 or n == len(keys):
                    print(f'  searched {n}/{len(keys)}', flush=True)
        return out

    def rerank_fn(query, hits):
        """Same call as app.models.rerank, but returns the scores and raises instead of silently falling back."""
        from app.models import _reranker
        pairs = [[query, h['metadata'].get('text', '')] for h in hits]
        scores = _reranker().compute_score(pairs, normalize=True, max_length=1024)
        return scores if isinstance(scores, list) else [scores]

    return search_fn, embed, chunk_embed_fn, prefetch, rerank_fn


def main(argv=None) -> list:
    root = Path(__file__).resolve().parents[2]
    ap = argparse.ArgumentParser(description='Sweep retrieval settings (no LLM, no reranker) and compare them.')
    ap.add_argument('--data', default=str(root / 'eval_data' / 'golden_data.jsonl'))
    ap.add_argument('--config', help='JSON experiment spec (see module docstring). Default: built-in one-at-a-time sweeps.')
    ap.add_argument('--mode', choices=('oat', 'full'), default='oat', help='oat = vary one setting at a time; full = cross product')
    ap.add_argument('--out', default=str(root / 'reports' / 'retrieval_experiments'), help='output path without extension')
    ap.add_argument('--no-rerank', action='store_true', help='skip configs with rerank=true (vector-only sweep)')
    args = ap.parse_args(argv)

    sys.path.insert(0, str(root))
    import os
    os.environ.setdefault('OTEL_SDK_DISABLED', 'true')     # no collector on localhost:4318 -> only log spam
    from app.config import settings
    spec = json.loads(Path(args.config).read_text(encoding='utf-8-sig')) if args.config else None
    cfg_s = settings()
    configs = expand_configs(spec, cfg_s.min_relevance, args.mode, cfg_s.reranker_min_score, not args.no_rerank)
    print(f'Running {len(configs)} configs on {Path(args.data).name} ...')

    search_fn, embed_fn, chunk_embed_fn, prefetch, rerank_fn = _production_fns()
    results = run_experiments(args.data, configs, search_fn, embed_fn, chunk_embed_fn, prefetch=prefetch,
                              rerank_fn=rerank_fn, progress=lambda i, n, name: print(f'[{i}/{n}] {name}'))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    md = render_comparison(results, Path(args.data).name)
    out.with_suffix('.md').write_text(md, encoding='utf-8')
    out.with_suffix('.json').write_text(json.dumps(results, indent=2, ensure_ascii=False, default=list), encoding='utf-8')
    print(md)
    print('wrote', out.with_suffix('.md'), 'and', out.with_suffix('.json'))
    return results


if __name__ == '__main__':
    main()
