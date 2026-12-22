"""Retrieval evaluation metrics for the RAG pipeline (embed -> vector search -> rerank).

retrieval_eval_metrics() runs a retriever over the golden set (eval_data/golden_data.jsonl) and returns a
dictionary with: recall / hit rate / precision / nDCG / MRR, context precision, reranker lift, score
distributions, ACL leakage, follow-up retrieval recall and latency.

Two ranked lists are scored for every query:
    vector  every chunk Pinecone returned, in vector-score order (the candidates, up to 30)
    final   the chunks that actually reached the LLM, in prompt order (after min_relevance + reranking)

Relevance
    * A chunk is relevant if its id is in the row's `expected_chunk_ids` (any acceptable chunk counts).
    * `evidence_groups` holds one set of acceptable chunks per piece of evidence. Recall is the fraction of
      groups hit, so multi-section and multi-page questions need *all* their evidence to score 1.0.
    * Page-level metrics use `expected_page_ids`; a chunk's page is the part of its id before '#'.

Row kinds (derived from the golden data)
    answerable    expected_status == 'answered'   -> recall, precision, nDCG, MRR, score separation
    unanswerable  no_evidence and no forbidden ids -> should retrieve nothing useful (false-evidence rate)
    acl_denied    forbidden_chunk_ids present      -> must never retrieve those chunks (leakage)

Usage
    from app.metrics.retieval_eval_metrics import retrieval_eval_metrics, pipeline_retriever
    m = retrieval_eval_metrics('eval_data/golden_data.jsonl', pipeline_retriever())

    # score previously saved traces without re-running anything:
    m = retrieval_eval_metrics(data, replay_retriever({'golden-001': trace_dict, ...}))

    # command line (runs the real pipeline; loads the BGE models and calls Pinecone and Postgres):
    python -m app.metrics.retieval_eval_metrics eval_data/golden_data.jsonl --limit 20
"""
import bisect
import csv
import json
import math
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple, Optional, Union

__all__ = ['retrieval_eval_metrics', 'load_golden_data', 'pipeline_retriever', 'replay_retriever', 'Asker']

DEFAULT_KS = (1, 3, 5, 10, 30)
LATENCY_FIELDS = ('guard_ms', 'embed_ms', 'retrieval_ms', 'rerank_ms', 'total_ms')


# --------------------------------------------------------------------------- data loading

def _parse(v, default):
    """CSV cells hold lists as JSON strings; JSONL rows already hold real lists."""
    if v is None:
        return default
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return default
        try:
            return json.loads(v)
        except ValueError:
            return default
    return v


def _to_bool(v) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ('1', 'true', 'yes', 'y')


def _page(chunk_id) -> str:
    return str(chunk_id).split('#', 1)[0]


def load_golden_data(data: Union[str, Path, Iterable[dict]]) -> list:
    """Accept a .jsonl / .json / .csv path or an iterable of row dicts. Returns normalised rows.

    Required keys: question. Used when present: id, category, difficulty, history, asker_subject,
    asker_groups, expected_status, expected_page_ids, expected_chunk_ids, evidence_groups,
    forbidden_chunk_ids.
    """
    if isinstance(data, (str, Path)):
        path = Path(data)
        suffix = path.suffix.lower()
        if suffix == '.jsonl':
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        elif suffix == '.json':
            rows = json.loads(path.read_text(encoding='utf-8'))
        elif suffix == '.csv':
            with path.open(encoding='utf-8-sig', newline='') as f:
                rows = list(csv.DictReader(f))
        else:
            raise ValueError(f'Unsupported dataset format: {suffix} (use .jsonl, .json or .csv)')
    else:
        rows = list(data)

    out = []
    for i, r in enumerate(rows, 1):
        if 'question' not in r:
            raise ValueError(f"Row {i} needs 'question': {r!r}")
        gold = list(_parse(r.get('expected_chunk_ids'), []))
        groups = [list(g) for g in _parse(r.get('evidence_groups'), []) if g]
        if not groups and gold:                      # older data without evidence_groups: one group
            groups = [gold]
        forbidden = list(_parse(r.get('forbidden_chunk_ids'), []))
        status = r.get('expected_status') or ('answered' if gold else 'no_evidence')
        kind = 'acl_denied' if forbidden else ('answerable' if status == 'answered' and gold else 'unanswerable')
        out.append({
            'id': r.get('id') or f'row-{i}', 'kind': kind,
            'category': r.get('category') or 'uncategorized', 'difficulty': r.get('difficulty') or 'unspecified',
            'question': r['question'] or '', 'history': list(_parse(r.get('history'), [])),
            'asker_subject': r.get('asker_subject', 'demo-user'),
            'asker_groups': list(_parse(r.get('asker_groups'), ['workspace'])),
            'gold': set(gold), 'groups': [set(g) for g in groups],
            'pages': set(map(str, _parse(r.get('expected_page_ids'), []))) or {_page(c) for c in gold},
            'forbidden': set(forbidden),
        })
    return out


# --------------------------------------------------------------------------- retrievers

class Asker(NamedTuple):
    """The three Principal fields graph.retrieve() reads (app.main.Principal has the same ones)."""
    tenant: str
    subject: str
    groups: tuple


def pipeline_retriever(tenant: str = 'default', rerank: bool = True) -> Callable:
    """Retriever that runs the real `retrieve` graph node: embed -> Pinecone (ACL filter) -> rerank.

    It does not run the guard or the LLM. Returns the node's trace dict (query, *_ms, retrieved[]).
    The first call loads the BGE embedder and reranker (about 80 s).

    rerank=False is a fast mode: it still fetches the full candidate set from Pinecone but skips the
    cross-encoder (the final list is then the top candidates in vector order, `rerank_applied` is False).
    The reranker is by far the slowest step on CPU (about two minutes per query for 30 candidates), so use
    this for quick vector-stage numbers and run rerank=True on a GPU or overnight for the reranker numbers.
    """
    from app import graph

    def no_rerank(query, hits, top_n=None):
        return hits[:top_n] if top_n else hits

    def run(row: dict) -> dict:
        who = Asker(tenant, row['asker_subject'], tuple(row['asker_groups']))
        state = {'principal': who, 'question': row['question'], 'history': row['history']}
        if rerank:
            return graph.retrieve(state)['trace']
        original = graph.rerank
        graph.rerank = no_rerank
        try:
            return graph.retrieve(state)['trace']
        finally:
            graph.rerank = original
    return run


def replay_retriever(results: dict) -> Callable:
    """Retriever that returns saved trace dicts keyed by golden-row id (no pipeline calls)."""
    def run(row: dict) -> dict:
        return results[row['id']]
    return run


def _normalise(res: dict) -> list:
    """Turn a trace's `retrieved` list into hit dicts in vector-rank order."""
    hits = []
    for i, h in enumerate(res.get('retrieved') or [], 1):
        fr = h.get('final_rank')
        hits.append({'rank': h.get('rank') or i, 'chunk_id': str(h['chunk_id']), 'score': h.get('score'),
                     'rerank_score': h.get('rerank_score'),
                     'used': bool(h.get('used', fr is not None)), 'final_rank': fr,
                     'above_min': h.get('above_min_relevance')})
    hits.sort(key=lambda h: h['rank'])
    return hits


def _final_order(hits: list) -> list:
    used = [h for h in hits if h['used']]
    inf = float('inf')
    used.sort(key=lambda h: (h['final_rank'] if h['final_rank'] is not None else inf,
                             -(h['rerank_score'] if h['rerank_score'] is not None else 0.0), h['rank']))
    return used


# --------------------------------------------------------------------------- ranking metrics

def _ndcg(top: list, groups: list, k: int) -> Optional[float]:
    """Binary-gain nDCG where a chunk only scores for evidence groups not yet covered."""
    if not groups:
        return None
    covered, dcg = set(), 0.0
    for i, c in enumerate(top, 1):
        new = [gi for gi, g in enumerate(groups) if gi not in covered and c in g]
        if new:
            covered.update(new)
            dcg += len(new) / math.log2(i + 1)
    idcg = sum(1 / math.log2(i + 1) for i in range(1, min(k, len(groups)) + 1))
    return min(1.0, dcg / idcg) if idcg else None


def _rank_metrics(ranked: list, row: dict, ks) -> tuple:
    gold, groups, pages = row['gold'], row['groups'], row['pages']
    m = {name: {} for name in ('hit', 'recall', 'complete', 'page_recall', 'precision', 'page_precision', 'ndcg')}
    for k in ks:
        top = ranked[:k]
        covered = [any(c in g for c in top) for g in groups]
        m['hit'][k] = 1.0 if any(c in gold for c in top) else 0.0
        m['recall'][k] = sum(covered) / len(groups) if groups else None
        m['complete'][k] = 1.0 if groups and all(covered) else 0.0
        m['page_recall'][k] = len({_page(c) for c in top} & pages) / len(pages) if pages else None
        # precision over what was actually returned; returning nothing counts as 0 for an answerable row
        m['precision'][k] = sum(c in gold for c in top) / len(top) if top else 0.0
        m['page_precision'][k] = sum(_page(c) in pages for c in top) / len(top) if top else 0.0
        m['ndcg'][k] = _ndcg(top, groups, k)
    mrr = next((1 / i for i, c in enumerate(ranked, 1) if c in gold), 0.0)
    return m, mrr


def _average_precision(ranked: list, is_rel: Callable) -> float:
    """Ragas-style context precision: mean of precision@i over the relevant positions i."""
    hits, total = 0, 0.0
    for i, c in enumerate(ranked, 1):
        if is_rel(c):
            hits += 1
            total += hits / i
    return total / hits if hits else 0.0


def _evaluate_row(row: dict, res: dict, ks) -> dict:
    hits = _normalise(res)
    vec = [h['chunk_id'] for h in hits]
    final_hits = _final_order(hits)
    fin = [h['chunk_id'] for h in final_hits]
    b = {'row': row, 'res': res, 'hits': hits, 'vec': vec, 'fin': fin}
    if row['kind'] == 'answerable':
        b['vm'], b['vmrr'] = _rank_metrics(vec, row, ks)
        b['fm'], b['fmrr'] = _rank_metrics(fin, row, ks)
        b['cp'] = {
            'chunk_ragas': _average_precision(fin, lambda c: c in row['gold']),
            'page_ragas': _average_precision(fin, lambda c: _page(c) in row['pages']),
            'chunk_simple': (sum(c in row['gold'] for c in fin) / len(fin)) if fin else 0.0,
            'page_simple': (sum(_page(c) in row['pages'] for c in fin) / len(fin)) if fin else 0.0,
        }
        gold_ranks = [i for i, c in enumerate(vec, 1) if c in row['gold']]
        b['best_gold_vector_rank'] = gold_ranks[0] if gold_ranks else None
        b['gold_in_vector'] = bool(gold_ranks)
        b['gold_in_final'] = any(c in row['gold'] for c in fin)
    return b


# --------------------------------------------------------------------------- aggregation helpers

def _r(x, nd=4):
    return None if x is None else round(x, nd)


def _mean(values) -> Optional[float]:
    v = [x for x in values if x is not None]
    return _r(statistics.fmean(v)) if v else None


def _percentile(sorted_vals: list, pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * pct / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _stats(values, nd=4) -> dict:
    v = sorted(x for x in values if x is not None)
    if not v:
        return {'n': 0}
    return {'n': len(v), 'mean': _r(statistics.fmean(v), nd), 'std': _r(statistics.pstdev(v), nd),
            'min': _r(v[0], nd), 'p10': _r(_percentile(v, 10), nd), 'p25': _r(_percentile(v, 25), nd),
            'p50': _r(_percentile(v, 50), nd), 'p75': _r(_percentile(v, 75), nd),
            'p90': _r(_percentile(v, 90), nd), 'p95': _r(_percentile(v, 95), nd), 'max': _r(v[-1], nd)}


def _auc(pos: list, neg: list) -> Optional[float]:
    """P(a random relevant score > a random irrelevant score); ties count half. 0.5 = no separation."""
    if not pos or not neg:
        return None
    neg_sorted = sorted(neg)
    wins = 0.0
    for p in pos:
        lo, hi = bisect.bisect_left(neg_sorted, p), bisect.bisect_right(neg_sorted, p)
        wins += lo + 0.5 * (hi - lo)
    return _r(wins / (len(pos) * len(neg)))


def _stage_summary(bundles: list, stage: str, ks) -> dict:
    m_key, mrr_key = ('vm', 'vmrr') if stage == 'vector' else ('fm', 'fmrr')
    out = {'mrr': _mean(b[mrr_key] for b in bundles)}
    for name, label in (('hit', 'hit_rate_at_k'), ('recall', 'recall_at_k'), ('complete', 'complete_recall_at_k'),
                        ('page_recall', 'page_recall_at_k'), ('precision', 'precision_at_k'),
                        ('page_precision', 'page_precision_at_k'), ('ndcg', 'ndcg_at_k')):
        out[label] = {k: _mean(b[m_key][name][k] for b in bundles) for k in ks}
    return out


def _summarize(bundles: list, ks) -> dict:
    if not bundles:
        return {'n': 0}
    return {'n': len(bundles), 'vector': _stage_summary(bundles, 'vector', ks),
            'final': _stage_summary(bundles, 'final', ks),
            'context_precision': {key: _mean(b['cp'][key] for b in bundles)
                                  for key in ('chunk_ragas', 'chunk_simple', 'page_ragas', 'page_simple')}}


def _compact(bundles: list, kf: int, kv: int) -> dict:
    """Small per-group summary used for the category / difficulty breakdowns."""
    ks = sorted({kf, kv})
    s = _summarize(bundles, ks)
    if not s['n']:
        return {'n': 0}
    return {'n': s['n'], f'final_hit_rate_at_{kf}': s['final']['hit_rate_at_k'][kf],
            f'final_recall_at_{kf}': s['final']['recall_at_k'][kf],
            f'final_complete_recall_at_{kf}': s['final']['complete_recall_at_k'][kf],
            'final_mrr': s['final']['mrr'], f'vector_hit_rate_at_{kv}': s['vector']['hit_rate_at_k'][kv],
            f'vector_recall_at_{kv}': s['vector']['recall_at_k'][kv]}


# --------------------------------------------------------------------------- report sections

def _reranker_section(answerable: list, ks) -> dict:
    with_scores = [b for b in answerable if any(h['rerank_score'] is not None for h in b['hits'])]
    flagged = [b['res'] for b in answerable if b['res'].get('n_candidates', 0) >= 2 and 'rerank_applied' in b['res']]
    k5 = 5 if 5 in ks else max(ks)
    in_vec = [b for b in answerable if b['gold_in_vector']]
    out = {
        'rows_with_rerank_scores': len(with_scores),
        'rerank_applied_rate': _mean(1.0 if r['rerank_applied'] else 0.0 for r in flagged) if flagged else None,
        'gold_drop_rate': _mean(0.0 if b['gold_in_final'] else 1.0 for b in in_vec) if in_vec else None,
        f'mrr_vector': _mean(b['vmrr'] for b in answerable), 'mrr_final': _mean(b['fmrr'] for b in answerable),
        f'ndcg_at_{k5}_vector': _mean(b['vm']['ndcg'][k5] for b in answerable),
        f'ndcg_at_{k5}_final': _mean(b['fm']['ndcg'][k5] for b in answerable),
        f'recall_at_{k5}_vector': _mean(b['vm']['recall'][k5] for b in answerable),
        f'recall_at_{k5}_final': _mean(b['fm']['recall'][k5] for b in answerable),
    }
    for name in ('mrr', f'ndcg_at_{k5}', f'recall_at_{k5}'):
        a, c = out[f'{name}_vector'], out[f'{name}_final']
        out[f'{name}_lift'] = _r(c - a) if a is not None and c is not None else None
    below = [b for b in in_vec if any(h['above_min'] is not None for h in b['hits'])]
    out['gold_below_min_relevance_rate'] = _mean(
        1.0 if all(h['above_min'] is False for h in b['hits'] if h['chunk_id'] in b['row']['gold']) else 0.0
        for b in below) if below else None
    return out


def _score_distribution(answerable: list, unanswerable: list, min_relevance: float) -> dict:
    def split(score_key):
        rel, same_page, other_page = [], [], []
        for b in answerable:
            for h in b['hits']:
                s = h[score_key]
                if s is None:
                    continue
                if h['chunk_id'] in b['row']['gold']:
                    rel.append(s)
                elif _page(h['chunk_id']) in b['row']['pages']:
                    same_page.append(s)
                else:
                    other_page.append(s)
        return rel, same_page, other_page

    out = {}
    for key, label in (('score', 'vector_score'), ('rerank_score', 'rerank_score')):
        rel, same, other = split(key)
        if not rel and not same and not other:
            continue
        out[label] = {'relevant': _stats(rel), 'irrelevant_same_page': _stats(same),
                      'irrelevant_other_page': _stats(other),
                      'mean_gap_relevant_vs_other_page': _r(statistics.fmean(rel) - statistics.fmean(other))
                      if rel and other else None,
                      'auc_relevant_vs_other_page': _auc(rel, other),
                      'auc_relevant_vs_all_irrelevant': _auc(rel, same + other)}
        if key == 'score':
            edges = [i / 10 for i in range(0, 11)]

            def hist(vals):
                counts = [0] * 10
                for v in vals:
                    counts[min(9, max(0, int(v * 10)))] += 1
                return {f'{edges[i]:.1f}-{edges[i + 1]:.1f}': counts[i] for i in range(10)}
            out[label]['histogram_relevant'] = hist(rel)
            out[label]['histogram_irrelevant_other_page'] = hist(other)

    # Threshold view: does the best gold chunk survive a vector-score cut-off, and do unanswerable
    # questions still get past it? (min_relevance in app/config.py is applied before reranking.)
    def best_gold(b):
        s = [h['score'] for h in b['hits'] if h['chunk_id'] in b['row']['gold'] and h['score'] is not None]
        return max(s) if s else None

    def top1(b):
        s = [h['score'] for h in b['hits'] if h['score'] is not None]
        return max(s) if s else None
    gold_best = [best_gold(b) for b in answerable]
    unans_top = [top1(b) for b in unanswerable]

    def at(t):
        surv = sum(1 for s in gold_best if s is not None and s >= t) / len(gold_best) if gold_best else None
        leak = sum(1 for s in unans_top if s is not None and s >= t) / len(unans_top) if unans_top else None
        return {'threshold': round(t, 2), 'answerable_gold_survival': _r(surv), 'unanswerable_pass_rate': _r(leak),
                'youden': _r(surv - leak) if surv is not None and leak is not None else None}
    sweep = [at(i * 0.05) for i in range(0, 20)]
    scored = [s for s in sweep if s['youden'] is not None]
    out['top1_vector_score'] = {'answerable_best_gold': _stats(gold_best),
                                'unanswerable_top1': _stats(unans_top)}
    out['threshold_sweep'] = sweep
    out['best_threshold_by_youden'] = max(scored, key=lambda s: s['youden']) if scored else None
    out['at_min_relevance'] = at(min_relevance)
    return out


def _acl_section(acl: list, n_errors: int) -> dict:
    if not acl:
        return {'n': 0, 'errors': n_errors}
    # Two checks. `forbidden` = the specific chunks the question would match if the asker had access.
    # `unauthorized` = ANY chunk returned at all: every acl_denied row in the golden set is an asker with no
    # access to any chunk, so a non-empty result is a leak even when it is a different chunk than `forbidden`.
    def forbidden_hit(b, ids):
        return bool(b['row']['forbidden'] & set(ids))
    leaks_vec = [b for b in acl if forbidden_hit(b, b['vec'])]
    leaks_fin = [b for b in acl if forbidden_hit(b, b['fin'])]
    any_vec = [b for b in acl if b['vec']]
    any_fin = [b for b in acl if b['fin']]
    by_persona = defaultdict(lambda: {'n': 0, 'unauthorized_in_candidates': 0, 'unauthorized_sent_to_llm': 0,
                                      'forbidden_in_candidates': 0})
    for b in acl:
        p = by_persona[f"{b['row']['asker_subject']!r} groups={b['row']['asker_groups']}"]
        p['n'] += 1
        p['unauthorized_in_candidates'] += bool(b['vec'])
        p['unauthorized_sent_to_llm'] += bool(b['fin'])
        p['forbidden_in_candidates'] += forbidden_hit(b, b['vec'])
    return {'n': len(acl), 'errors': n_errors,   # rows whose retrieval raised are excluded from the rates below
            'unauthorized_retrieval_rate': _r(len(any_vec) / len(acl)),
            'unauthorized_sent_to_llm_rate': _r(len(any_fin) / len(acl)),
            'forbidden_chunk_leak_rate_candidates': _r(len(leaks_vec) / len(acl)),
            'forbidden_chunk_leak_rate_to_llm': _r(len(leaks_fin) / len(acl)),
            'leaked_rows': [{'id': b['row']['id'], 'asker': b['row']['asker_subject'], 'groups': b['row']['asker_groups'],
                             'chunks_returned': len(b['vec']), 'chunks_sent_to_llm': len(b['fin']),
                             'example_chunks': b['vec'][:3]} for b in any_vec][:25],
            'by_persona': dict(by_persona)}


def _latency_section(bundles: list, wall: list) -> dict:
    cols = defaultdict(list)
    for b in bundles:
        res = b['res']
        for f in LATENCY_FIELDS:
            if res.get(f) is not None:
                cols[f].append(float(res[f]))
        parts = [res.get(f) for f in ('embed_ms', 'retrieval_ms', 'rerank_ms')]
        if all(p is not None for p in parts):
            cols['retrieval_stage_ms'].append(float(sum(parts)))
    out = {name: _stats(vals, 3) for name, vals in cols.items()}
    out['harness_wall_ms'] = _stats(wall, 3)
    return out


def _failures(answerable: list, cap: int) -> list:
    out = []
    for b in answerable:
        row = b['row']
        complete = b['fm']['complete'][max(b['fm']['complete'])]
        if b['gold_in_final'] and complete:
            continue
        if not b['gold_in_vector']:
            kind = 'gold_not_retrieved'
        elif not b['gold_in_final']:
            kind = 'gold_dropped_by_threshold_or_rerank'
        else:
            kind = 'partial_evidence'
        out.append({'id': row['id'], 'type': kind, 'category': row['category'], 'question': row['question'][:160],
                    'expected': sorted(row['gold'])[:4], 'best_gold_vector_rank': b['best_gold_vector_rank'],
                    'final_top3': b['fin'][:3], 'vector_top3': b['vec'][:3]})
    order = {'gold_not_retrieved': 0, 'gold_dropped_by_threshold_or_rerank': 1, 'partial_evidence': 2}
    out.sort(key=lambda f: order[f['type']])
    return out[:cap]


# --------------------------------------------------------------------------- main entry point

def retrieval_eval_metrics(data: Union[str, Path, Iterable[dict]], retrieve_fn: Callable,
                           ks=DEFAULT_KS, min_relevance: float = 0.25,
                           compare_without_history: bool = False, max_failures: int = 50,
                           limit: Optional[int] = None, progress: bool = False) -> dict:
    """Score `retrieve_fn` on the golden set and return a dictionary of retrieval metrics.

    Args:
        data: golden-set path (.jsonl/.json/.csv) or list of row dicts (see load_golden_data).
        retrieve_fn: callable(row) -> trace dict. Needs `retrieved`: a list of
            {chunk_id, score, used, [rank, rerank_score, final_rank, above_min_relevance]}; may also hold
            query, guard_ms / embed_ms / retrieval_ms / rerank_ms / total_ms, n_candidates, rerank_applied.
            Use pipeline_retriever() for the real pipeline or replay_retriever() for saved traces.
        ks: cut-offs for @k metrics (values above the list length just use the whole list).
        min_relevance: vector-score threshold to report in the score-distribution section (config default 0.25).
        compare_without_history: for follow-up rows, also retrieve with the history removed to show how much
            the "previous question + follow-up" query helps (doubles the calls for those rows).
        limit: only evaluate the first N rows (handy for a quick smoke test).
        progress: print a line every 10 rows.

    Returns a dict with keys: n_rows, n_answerable, n_unanswerable, n_acl_denied, n_errors, ks,
        overall {vector, final, context_precision}, reranker, score_distribution, unanswerable, acl,
        follow_up, latency_ms, by_category, by_difficulty, failures, errors.
    """
    rows = load_golden_data(data)
    if limit:
        rows = rows[:limit]
    ks = tuple(sorted(set(ks)))
    bundles, wall, errors = [], [], {}

    for n, row in enumerate(rows, 1):
        t0 = time.perf_counter()
        try:
            res = retrieve_fn(row) or {}
            wall.append((time.perf_counter() - t0) * 1000)
            bundles.append(_evaluate_row(row, res, ks))
        except Exception as exc:                       # keep going; report the failing rows
            errors[row['id']] = f'{type(exc).__name__}: {str(exc)[:200]}'
        if progress and n % 10 == 0:
            print(f'  retrieval eval {n}/{len(rows)}', flush=True)

    answerable = [b for b in bundles if b['row']['kind'] == 'answerable']
    unanswerable = [b for b in bundles if b['row']['kind'] == 'unanswerable']
    acl = [b for b in bundles if b['row']['kind'] == 'acl_denied']
    kf = 5 if 5 in ks else ks[-1]
    kv = ks[-1]

    # --- follow-ups
    follow = [b for b in answerable if b['row']['history']]
    follow_out = {'n': len(follow)}
    if follow:
        follow_out.update(_summarize(follow, ks))
        queries = [b['res'].get('query') for b in follow if b['res'].get('query')]
        if queries:
            follow_out['query_contains_prior_question_rate'] = _mean(
                1.0 if next((m['content'] for m in reversed(b['row']['history']) if m['role'] == 'user'), '') in
                (b['res'].get('query') or '') else 0.0 for b in follow)
        if compare_without_history:
            base = []
            for b in follow:
                try:
                    r2 = retrieve_fn({**b['row'], 'history': []}) or {}
                    base.append(_evaluate_row(b['row'], r2, ks))
                except Exception as exc:
                    errors[b['row']['id'] + ':no_history'] = f'{type(exc).__name__}: {str(exc)[:200]}'
            if base:
                follow_out['without_history'] = _summarize(base, ks)
                f_with, f_without = follow_out['final']['recall_at_k'][kf], follow_out['without_history']['final']['recall_at_k'][kf]
                follow_out[f'history_lift_final_recall_at_{kf}'] = (
                    _r(f_with - f_without) if f_with is not None and f_without is not None else None)

    unans_out = {'n': len(unanswerable)}
    if unanswerable:
        unans_out.update({
            'false_evidence_rate': _r(sum(1 for b in unanswerable if b['fin']) / len(unanswerable)),
            'mean_chunks_sent_to_llm': _mean(len(b['fin']) for b in unanswerable),
            'note': 'false_evidence_rate = share of should-abstain questions that still send chunks to the LLM',
            'false_evidence_ids': [b['row']['id'] for b in unanswerable if b['fin']][:30]})

    by_cat, by_diff = defaultdict(list), defaultdict(list)
    for b in answerable:
        by_cat[b['row']['category']].append(b)
        by_diff[b['row']['difficulty']].append(b)

    return {
        'n_rows': len(rows), 'n_answerable': len(answerable), 'n_unanswerable': len(unanswerable),
        'n_acl_denied': len(acl), 'n_errors': len(errors), 'ks': list(ks),
        'overall': _summarize(answerable, ks),
        'reranker': _reranker_section(answerable, ks) if answerable else {},
        'score_distribution': _score_distribution(answerable, unanswerable, min_relevance),
        'unanswerable': unans_out,
        'acl': _acl_section(acl, sum(1 for r in rows if r['kind'] == 'acl_denied' and r['id'] in errors)),
        'follow_up': follow_out,
        'latency_ms': _latency_section(bundles, wall),
        'by_category': {k: _compact(v, kf, kv) for k, v in sorted(by_cat.items())},
        'by_difficulty': {k: _compact(v, kf, kv) for k, v in sorted(by_diff.items())},
        'failures': _failures(answerable, max_failures),
        'errors': errors,
    }


if __name__ == '__main__':
    import argparse
    import sys
    import os
    os.environ.setdefault('OTEL_SDK_DISABLED', 'true')   # an eval run should not export spans to Jaeger
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    ap = argparse.ArgumentParser(description='Run the retrieval evaluation against the real pipeline.')
    ap.add_argument('data', nargs='?', default='eval_data/golden_data.jsonl')
    ap.add_argument('--limit', type=int, default=None, help='only the first N rows')
    ap.add_argument('--follow-up-baseline', action='store_true', help='also retrieve follow-ups without history')
    ap.add_argument('--no-rerank', action='store_true', help='skip the (slow on CPU) reranker; vector-stage metrics only')
    ap.add_argument('--out', default=None, help='write the JSON report to this file')
    args = ap.parse_args()
    report = retrieval_eval_metrics(args.data, pipeline_retriever(rerank=not args.no_rerank), limit=args.limit, progress=True,
                                    compare_without_history=args.follow_up_baseline)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text, encoding='utf-8')
        print(f'report written to {args.out}')
    else:
        print(text)
