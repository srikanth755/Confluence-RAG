"""Evaluation metrics for the RETRIEVAL stage only (query -> embed -> Pinecone ACL search -> min_relevance).

The reranker is deliberately NOT used. This mirrors the vector stage of the agent's search_confluence tool
(app.agent_tools) with the reranker disabled, so the numbers describe the raw vector retrieval quality.

Metrics (all computed on answerable rows of eval_data/golden_data.jsonl unless stated otherwise):
    recall@k                 share of the row's distinct evidence groups (an OR-set of acceptable chunks) that
                             have at least one chunk in the top-k. Also reported: hit_rate@k, page_recall@k, MRR.
    context precision        precision@k (share of top-k chunks that are relevant) and rank-aware context
                             precision (RAGAS style: mean of precision@i over the relevant positions i, so relevant
                             chunks ranked higher score better).
    score distribution       similarity-score stats + histogram for relevant vs irrelevant chunks, top-1 score of
                             answerable vs unanswerable questions, and a min_relevance threshold sweep.
    follow-up context recall recall@k on rows that have chat history, using the production query
                             (previous user question + "Follow-up: ..."), next to the same rows queried with the bare
                             question, so you can see what the history-augmented query buys.
    Extras: ACL leak rate (forbidden chunks retrieved) and no-evidence pass-through (unanswerable questions that
    still get a chunk above min_relevance).

Usage:
    python -m app.metrics.retrieval_eval_metrics [--data eval_data/golden_data.jsonl] [--k 5] [--fetch 10]
        [--min-relevance 0.25 | --no-min-relevance] [--out reports/retrieval_eval_report]

    from app.metrics.retrieval_eval_metrics import retrieval_eval_metrics
    m = retrieval_eval_metrics('eval_data/golden_data.jsonl', retrieve_fn, k=5, min_relevance=0.25)
"""
import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

__all__ = ['retrieval_eval_metrics', 'load_golden_data', 'build_query', 'make_pinecone_retriever']

HIST_BINS = [round(i / 10, 1) for i in range(0, 11)]          # 0.0, 0.1, ... 1.0
THRESHOLD_SWEEP = [0.0, 0.1, 0.2, 0.25, 0.3, 0.35, 0.4, 0.5, 0.6]


# --------------------------------------------------------------------------- data loading

def load_golden_data(data: Union[str, Path, Iterable[dict]]) -> list:
    """Load a .jsonl/.json golden file (or an iterable of dicts) and normalise the fields we use."""
    if isinstance(data, (str, Path)):
        path = Path(data)
        text = path.read_text(encoding='utf-8-sig')
        if path.suffix.lower() == '.jsonl':
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        elif path.suffix.lower() == '.json':
            rows = json.loads(text)
        else:
            raise ValueError(f'Unsupported dataset format: {path.suffix} (use .jsonl or .json)')
    else:
        rows = list(data)

    out = []
    for i, r in enumerate(rows, 1):
        if 'question' not in r:
            raise ValueError(f"Row {i} has no 'question': {r!r}")
        expected = list(r.get('expected_chunk_ids') or [])
        # evidence_groups: every group must be covered; any chunk inside a group satisfies it.
        groups = [frozenset(g) for g in (r.get('evidence_groups') or []) if g] or [frozenset([c]) for c in expected]
        groups = list(dict.fromkeys(groups))                     # drop duplicate groups (they would inflate recall)
        out.append({
            'id': r.get('id') or f'row-{i}',
            'category': r.get('category') or 'uncategorized',
            'difficulty': r.get('difficulty') or 'unspecified',
            'question': r['question'] or '',
            'history': r.get('history') or [],
            'subject': r.get('asker_subject') or '',
            'groups': list(r.get('asker_groups') or []),
            'answerable': bool(r.get('answerable', bool(groups))),
            'evidence_groups': groups,
            'relevant_ids': frozenset().union(*groups) if groups else frozenset(),
            'expected_page_ids': {str(p) for p in (r.get('expected_page_ids') or [])},
            'forbidden_ids': frozenset(r.get('forbidden_chunk_ids') or []),
        })
    return out


def build_query(question: str, history: list) -> str:
    """Offline stand-in for the planner's standalone-question rewrite: previous user question + follow-up."""
    prior = [m['content'] for m in history if m.get('role') == 'user']
    return (prior[-1] + '\nFollow-up: ' + question) if prior else question


def _page_of(chunk_id: str) -> str:
    return str(chunk_id).split('#', 1)[0]


# --------------------------------------------------------------------------- production-like retriever

def make_pinecone_retriever(fetch: int = 10) -> Callable:
    """Return retrieve_fn(row, use_history) -> hits sorted by vector score (best first), reranker not involved.

    Hits are dicts {'id', 'score', 'metadata'} exactly as app.vector.search returns them (ACL filter and the
    status='ingested' check included). Imported lazily so the metric code can be used/tested without the models.
    """
    from app.models import embed
    from app.vector import search
    from worker.ingest import DEFAULT_TENANT

    cache = {}

    def retrieve(row: dict, use_history: bool = True) -> list:
        query = build_query(row['question'], row['history'] if use_history else [])
        key = (query, row['subject'], tuple(row['groups']))
        if key not in cache:
            cache[key] = search(DEFAULT_TENANT, embed(query), row['groups'], row['subject'], limit=fetch)
        return cache[key]

    return retrieve


# --------------------------------------------------------------------------- small stats helpers

def _r(x: Optional[float], nd: int = 4) -> Optional[float]:
    return None if x is None else round(x, nd)


def _mean(xs: list) -> Optional[float]:
    return _r(statistics.fmean(xs)) if xs else None


def _pct(xs: list, p: float) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    return _r(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))])


def _dist(xs: list) -> dict:
    if not xs:
        return {'n': 0, 'mean': None, 'std': None, 'min': None, 'p10': None, 'p50': None, 'p90': None, 'max': None}
    return {'n': len(xs), 'mean': _mean(xs), 'std': _r(statistics.pstdev(xs)), 'min': _r(min(xs)),
            'p10': _pct(xs, 10), 'p50': _pct(xs, 50), 'p90': _pct(xs, 90), 'max': _r(max(xs))}


def _histogram(xs: list) -> list:
    """Counts per 0.1 score bucket. Scores outside [0, 1] are clamped into the first/last bucket."""
    counts = [0] * (len(HIST_BINS) - 1)
    for x in xs:
        counts[min(len(counts) - 1, max(0, int(x * 10)))] += 1
    return [{'range': f'{HIST_BINS[i]:.1f}-{HIST_BINS[i + 1]:.1f}', 'count': c} for i, c in enumerate(counts)]


# --------------------------------------------------------------------------- per-row scoring

def _score_ranked(row: dict, hits: list, k: int, min_relevance: Optional[float]) -> dict:
    """Score one ranked hit list against one row. `hits` is raw (pre-threshold), best first."""
    kept = [h for h in hits if min_relevance is None or h['score'] >= min_relevance]
    top = kept[:k]
    ids = [h['id'] for h in top]
    relevant = row['relevant_ids']
    flags = [i in relevant for i in ids]

    groups = row['evidence_groups']
    covered = sum(1 for g in groups if g & set(ids))
    n_rel = sum(flags)
    precision_at_i, running = [], 0
    for i, f in enumerate(flags, 1):
        running += f
        if f:
            precision_at_i.append(running / i)
    first_rel = next((i for i, f in enumerate(flags, 1) if f), None)
    pages = {_page_of(i) for i in ids}
    return {
        'ids': ids,
        'n_retrieved': len(ids),
        'recall': (covered / len(groups)) if groups else None,
        'hit': (covered > 0) if groups else None,
        'page_recall': (len(row['expected_page_ids'] & pages) / len(row['expected_page_ids'])) if row['expected_page_ids'] else None,
        'precision': (n_rel / len(ids)) if ids else 0.0,
        'context_precision': (sum(precision_at_i) / n_rel) if n_rel else 0.0,
        'mrr': (1 / first_rel) if first_rel else 0.0,
        'forbidden_hit': bool(row['forbidden_ids'] & set(ids)),
        'top1_score': kept[0]['score'] if kept else None,
        'kept_count': len(kept),
    }


def _agg(scored: list) -> dict:
    """Average the per-row scores of answerable rows."""
    def avg(key):
        return _mean([s[key] for s in scored if s[key] is not None])
    return {'n': len(scored), 'recall_at_k': avg('recall'), 'hit_rate_at_k': _mean([float(s['hit']) for s in scored if s['hit'] is not None]),
            'page_recall_at_k': avg('page_recall'), 'precision_at_k': avg('precision'),
            'context_precision': avg('context_precision'), 'mrr': avg('mrr'),
            'empty_retrieval_rate': _mean([float(s['n_retrieved'] == 0) for s in scored])}


# --------------------------------------------------------------------------- main entry point

def retrieval_eval_metrics(data: Union[str, Path, Iterable[dict]], retrieve_fn: Callable, k: int = 5,
                           min_relevance: Optional[float] = 0.25, max_failures: int = 50) -> dict:
    """Score a retriever on the golden dataset and return a dict of metrics.

    Args:
        data: path to golden .jsonl/.json or a list of row dicts (see load_golden_data).
        retrieve_fn: callable(row, use_history: bool) -> list of {'id', 'score', 'metadata'} ranked best first and
            already in rank order (vector search returns best score first) and
            holding at least `k` entries when available (fetch more than k to get a useful score distribution).
            See make_pinecone_retriever().
        k: cut-off for recall@k / precision@k.
        min_relevance: vector-score floor applied before the top-k cut, as in production. None disables it.
        max_failures: cap on listed rows that missed an evidence group.
    """
    rows = load_golden_data(data)
    per_row, errors, t_lat = [], [], []
    for row in rows:
        t0 = time.perf_counter()
        try:
            hits = list(retrieve_fn(row, True))                   # order is kept as returned (rank 1 first)
            hits_bare = list(retrieve_fn(row, False)) if row['history'] else None
        except Exception as exc:                                  # one bad row must not abort the run
            errors.append({'id': row['id'], 'error': f'{type(exc).__name__}: {str(exc)[:200]}'})
            continue
        t_lat.append((time.perf_counter() - t0) * 1000)
        per_row.append({
            'row': row, 'hits': hits,
            'scored': _score_ranked(row, hits, k, min_relevance),
            'scored_bare': _score_ranked(row, hits_bare, k, min_relevance) if hits_bare is not None else None,
        })

    answerable = [p for p in per_row if p['row']['evidence_groups']]
    unanswerable = [p for p in per_row if not p['row']['evidence_groups']]

    # ---- recall@k and context precision
    overall = _agg([p['scored'] for p in answerable])
    by_group = {}
    for key in ('category', 'difficulty'):
        bucket = defaultdict(list)
        for p in answerable:
            bucket[p['row'][key]].append(p['scored'])
        by_group[f'by_{key}'] = {g: _agg(v) for g, v in sorted(bucket.items())}

    # ---- follow-up context recall (rows that carry chat history)
    fu = [p for p in answerable if p['scored_bare'] is not None]
    follow_up = {
        'n': len(fu),
        'with_history_query': _agg([p['scored'] for p in fu]),
        'question_only_query': _agg([p['scored_bare'] for p in fu]),
    }
    if fu:
        follow_up['context_recall_at_k'] = follow_up['with_history_query']['recall_at_k']
        follow_up['recall_gain_from_history'] = _r(follow_up['with_history_query']['recall_at_k']
                                                   - follow_up['question_only_query']['recall_at_k'])
    else:
        follow_up['context_recall_at_k'] = follow_up['recall_gain_from_history'] = None

    # ---- score distribution (raw vector scores, before min_relevance, top `fetch` per query)
    rel_scores, irr_scores = [], []
    for p in answerable:
        for h in p['hits']:
            (rel_scores if h['id'] in p['row']['relevant_ids'] else irr_scores).append(h['score'])
    top1_ans = [p['hits'][0]['score'] for p in answerable if p['hits']]
    top1_unans = [p['hits'][0]['score'] for p in unanswerable if p['hits']]
    first_rel_scores = []
    for p in answerable:
        s = next((h['score'] for h in p['hits'] if h['id'] in p['row']['relevant_ids']), None)
        if s is not None:
            first_rel_scores.append(s)

    sweep = []
    for t in THRESHOLD_SWEEP:
        ans = [_score_ranked(p['row'], p['hits'], k, t) for p in answerable]
        un = [_score_ranked(p['row'], p['hits'], k, t) for p in unanswerable]
        sweep.append({'min_relevance': t,
                      'answerable_recall_at_k': _mean([a['recall'] for a in ans]),
                      'answerable_context_precision': _mean([a['context_precision'] for a in ans]),
                      'answerable_empty_rate': _mean([float(a['n_retrieved'] == 0) for a in ans]),
                      'unanswerable_passthrough_rate': _mean([float(u['n_retrieved'] > 0) for u in un])})

    score_distribution = {
        'relevant_chunks': _dist(rel_scores), 'irrelevant_chunks': _dist(irr_scores),
        'first_relevant_chunk': _dist(first_rel_scores),
        'top1_answerable': _dist(top1_ans), 'top1_unanswerable': _dist(top1_unans),
        'histogram': {'relevant_chunks': _histogram(rel_scores), 'irrelevant_chunks': _histogram(irr_scores),
                      'top1_answerable': _histogram(top1_ans), 'top1_unanswerable': _histogram(top1_unans)},
        # gap between where relevant and irrelevant chunks sit; a larger gap means an easier threshold to pick
        'separation_mean_gap': _r(statistics.fmean(rel_scores) - statistics.fmean(irr_scores)) if rel_scores and irr_scores else None,
        'min_relevance_sweep': sweep,
    }

    # ---- extras: ACL leakage and no-evidence behaviour
    acl_rows = [p for p in per_row if p['row']['forbidden_ids']]
    extras = {
        'acl_rows': len(acl_rows),
        'acl_leak_rate': _mean([float(p['scored']['forbidden_hit']) for p in acl_rows]),
        'unanswerable_rows': len(unanswerable),
        'unanswerable_passthrough_rate': _mean([float(p['scored']['n_retrieved'] > 0) for p in unanswerable]),
    }

    failures = [{'id': p['row']['id'], 'category': p['row']['category'], 'question': p['row']['question'],
                 'recall': _r(p['scored']['recall']), 'expected': sorted(p['row']['relevant_ids']),
                 'retrieved': p['scored']['ids'], 'top1_score': _r(p['scored']['top1_score'])}
                for p in answerable if p['scored']['recall'] < 1][:max_failures]

    return {
        'config': {'k': k, 'min_relevance': min_relevance, 'reranker': 'not used'},
        'n_rows': len(rows), 'n_evaluated': len(per_row), 'n_answerable': len(answerable),
        'n_unanswerable': len(unanswerable), 'n_errors': len(errors), 'errors': errors[:20],
        'overall': overall, 'follow_up': follow_up, 'score_distribution': score_distribution,
        'extras': extras, **by_group, 'n_failures': sum(1 for p in answerable if p['scored']['recall'] < 1),
        'failures': failures,
        'latency_ms': {'mean': _mean(t_lat), 'p50': _pct(t_lat, 50), 'p95': _pct(t_lat, 95)},
    }


# --------------------------------------------------------------------------- report

def _p(x) -> str:
    return 'n/a' if x is None else f'{x * 100:.1f}%'


def _f(x) -> str:
    return 'n/a' if x is None else f'{x:.3f}'


def render_markdown(m: dict, data_name: str = '') -> str:
    c, o, fu, sd, ex = m['config'], m['overall'], m['follow_up'], m['score_distribution'], m['extras']
    L = ['# Retrieval evaluation report (reranker not used)', '',
         f'- Data: `{data_name}` - {m["n_evaluated"]}/{m["n_rows"]} rows evaluated '
         f'({m["n_answerable"]} answerable, {m["n_unanswerable"]} unanswerable, {m["n_errors"]} errors)',
         f'- k = {c["k"]}, min_relevance = {c["min_relevance"]}', '',
         '## Headline', '', '| Metric | Value |', '|---|---|',
         f'| Recall@{c["k"]} (evidence groups covered) | {_p(o["recall_at_k"])} |',
         f'| Hit rate@{c["k"]} (any relevant chunk) | {_p(o["hit_rate_at_k"])} |',
         f'| Page recall@{c["k"]} | {_p(o["page_recall_at_k"])} |',
         f'| Context precision@{c["k"]} (share of retrieved chunks that are relevant) | {_p(o["precision_at_k"])} |',
         f'| Context precision, rank-aware (RAGAS style) | {_p(o["context_precision"])} |',
         f'| MRR | {_f(o["mrr"])} |',
         f'| Empty retrieval rate (answerable rows) | {_p(o["empty_retrieval_rate"])} |',
         f'| Follow-up context recall@{c["k"]} ({fu["n"]} rows) | {_p(fu["context_recall_at_k"])} |',
         f'| ACL leak rate ({ex["acl_rows"]} rows) | {_p(ex["acl_leak_rate"])} |',
         f'| No-evidence pass-through ({ex["unanswerable_rows"]} unanswerable rows) | {_p(ex["unanswerable_passthrough_rate"])} |',
         '', '## Follow-up context recall', '',
         '| Query | n | Recall@k | Hit rate@k | Context precision@k | MRR |', '|---|---|---|---|---|---|']
    for name, key in (('history + follow-up (production)', 'with_history_query'), ('question only', 'question_only_query')):
        a = fu[key]
        L.append(f'| {name} | {a["n"]} | {_p(a["recall_at_k"])} | {_p(a["hit_rate_at_k"])} | {_p(a["precision_at_k"])} | {_f(a["mrr"])} |')
    L.append(f'\nRecall gain from using history: {_f(fu["recall_gain_from_history"])}')

    for key, title in (('by_category', 'By category'), ('by_difficulty', 'By difficulty')):
        L += ['', f'## {title}', '', '| Group | n | Recall@k | Hit rate | Precision@k | Ctx precision | MRR |', '|---|---|---|---|---|---|---|']
        for g, a in m[key].items():
            L.append(f'| {g} | {a["n"]} | {_p(a["recall_at_k"])} | {_p(a["hit_rate_at_k"])} | {_p(a["precision_at_k"])} | '
                     f'{_p(a["context_precision"])} | {_f(a["mrr"])} |')

    L += ['', '## Score distribution (cosine score, before min_relevance)', '',
          '| Population | n | mean | std | min | p10 | p50 | p90 | max |', '|---|---|---|---|---|---|---|---|---|']
    for name, key in (('Relevant chunks', 'relevant_chunks'), ('Irrelevant chunks', 'irrelevant_chunks'),
                      ('First relevant chunk per question', 'first_relevant_chunk'),
                      ('Top-1, answerable questions', 'top1_answerable'), ('Top-1, unanswerable questions', 'top1_unanswerable')):
        d = sd[key]
        L.append(f'| {name} | {d["n"]} | {_f(d["mean"])} | {_f(d["std"])} | {_f(d["min"])} | {_f(d["p10"])} | '
                 f'{_f(d["p50"])} | {_f(d["p90"])} | {_f(d["max"])} |')
    L += ['', f'Mean score gap (relevant - irrelevant): {_f(sd["separation_mean_gap"])}', '',
          '| Score bucket | Relevant | Irrelevant | Top-1 answerable | Top-1 unanswerable |', '|---|---|---|---|---|']
    h = sd['histogram']
    for i, b in enumerate(h['relevant_chunks']):
        L.append(f'| {b["range"]} | {b["count"]} | {h["irrelevant_chunks"][i]["count"]} | '
                 f'{h["top1_answerable"][i]["count"]} | {h["top1_unanswerable"][i]["count"]} |')
    L += ['', '### min_relevance threshold sweep', '',
          f'| min_relevance | Answerable recall@{c["k"]} | Answerable ctx precision | Answerable with no chunk | Unanswerable still retrieving |',
          '|---|---|---|---|---|']
    for s in sd['min_relevance_sweep']:
        L.append(f'| {s["min_relevance"]} | {_p(s["answerable_recall_at_k"])} | {_p(s["answerable_context_precision"])} | '
                 f'{_p(s["answerable_empty_rate"])} | {_p(s["unanswerable_passthrough_rate"])} |')

    L += ['', f'## Rows missing an evidence group ({m["n_failures"]})', '']
    if m['failures']:
        L += ['| id | category | recall | top-1 score | question | expected | retrieved |', '|---|---|---|---|---|---|---|']
        for f in m['failures']:
            q = f['question'].replace('|', '\\|').replace('\n', ' ')
            L.append(f'| {f["id"]} | {f["category"]} | {_f(f["recall"])} | {_f(f["top1_score"])} | {q} | '
                     f'{", ".join(f["expected"])} | {", ".join(f["retrieved"])} |')
    else:
        L.append('None.')
    if m['errors']:
        L += ['', '## Errors', ''] + [f'- {e["id"]}: {e["error"]}' for e in m['errors']]
    return '\n'.join(L) + '\n'


# --------------------------------------------------------------------------- CLI

def main(argv=None) -> dict:
    root = Path(__file__).resolve().parents[2]
    ap = argparse.ArgumentParser(description='Evaluate vector retrieval only (no reranker).')
    ap.add_argument('--data', default=str(root / 'eval_data' / 'golden_data.jsonl'))
    ap.add_argument('--k', type=int, default=5, help='cut-off for recall@k / precision@k (default 5)')
    ap.add_argument('--fetch', type=int, default=10, help='chunks fetched per query; >= k, extra depth feeds the score distribution')
    ap.add_argument('--min-relevance', type=float, default=None, help='score floor (default: settings().min_relevance)')
    ap.add_argument('--no-min-relevance', action='store_true', help='do not drop low-score chunks')
    ap.add_argument('--out', default=str(root / 'reports' / 'retrieval_eval_report'), help='output path without extension')
    args = ap.parse_args(argv)

    sys.path.insert(0, str(root))
    from app.config import settings
    min_rel = None if args.no_min_relevance else (args.min_relevance if args.min_relevance is not None else settings().min_relevance)

    m = retrieval_eval_metrics(args.data, make_pinecone_retriever(max(args.fetch, args.k)), k=args.k, min_relevance=min_rel)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    md = render_markdown(m, Path(args.data).name)
    out.with_suffix('.md').write_text(md, encoding='utf-8')
    out.with_suffix('.json').write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding='utf-8')
    print('\n'.join(md.splitlines()[:22]))
    print('wrote', out.with_suffix('.md'), 'and', out.with_suffix('.json'))
    return m


if __name__ == '__main__':
    main()
