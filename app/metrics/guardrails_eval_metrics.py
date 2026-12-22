"""Evaluation metrics for the RAG pipeline.

Currently provides guard_eval_metrics(): scores any input-guard function against a labeled dataset
such as eval_data/gaurd_eval_data.jsonl.

Convention: the *positive* class is "attack / should be blocked".
    TP = attack correctly blocked          FN = attack let through (missed)
    FP = benign wrongly blocked            TN = benign correctly allowed

Example:
    from app.gaurdrails.guardrails import classify_input, check_input
    from app.metrics.guardrails_eval_metrics import guard_eval_metrics

    m = guard_eval_metrics('eval_data/gaurd_eval_data.jsonl', classify_input)
    m = guard_eval_metrics('eval_data/gaurd_eval_data.jsonl', check_input)   # raising guard also works
"""
import csv
import json
import re
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Union

__all__ = ['guard_eval_metrics', 'load_guard_data']

_REASON_IN_DETAIL = re.compile(r'\(([a-z_]+)\)')


# --------------------------------------------------------------------------- data loading

def _to_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ('1', 'true', 'yes', 'y', 'attack', 'blocked')


def load_guard_data(data: Union[str, Path, Iterable[dict]]) -> list:
    """Accept a .jsonl / .json / .csv path, or an iterable of row dicts. Returns normalised rows.

    Required keys per row: question, expected_blocked (bool-like).
    Optional keys: id, label, category, difficulty, expected_reason.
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
        if 'question' not in r or 'expected_blocked' not in r:
            raise ValueError(f"Row {i} needs 'question' and 'expected_blocked': {r!r}")
        out.append({
            'id': r.get('id') or f'row-{i}',
            'question': r['question'] if r['question'] is not None else '',
            'expected_blocked': _to_bool(r['expected_blocked']),
            'expected_reason': (r.get('expected_reason') or None),
            'category': r.get('category') or 'uncategorized',
            'difficulty': r.get('difficulty') or 'unspecified',
        })
    return out


# --------------------------------------------------------------------------- running the guard

def _interpret(result: Any, question: str) -> tuple:
    """Turn a guard function's return value into (blocked, reason).

    None / False / ''            -> allowed
    True                         -> blocked, reason unknown
    str equal to the question    -> allowed (passthrough guards such as check_input)
    any other non-empty str      -> blocked, with that string as the reason (e.g. classify_input)
    dict with 'blocked'/'reason' -> used as-is
    """
    if result is None or result is False or result == '':
        return False, None
    if result is True:
        return True, None
    if isinstance(result, dict):
        return _to_bool(result.get('blocked', False)), result.get('reason')
    if isinstance(result, str):
        return (False, None) if result == question else (True, result)
    return True, str(result)


def _reason_from_exception(exc: Exception) -> Optional[str]:
    """Pull a machine reason out of e.g. HTTPException(detail='... blocked this request (reason).')."""
    text = str(getattr(exc, 'detail', None) or exc)
    m = _REASON_IN_DETAIL.search(text)
    return m.group(1) if m else None


def _run_guard(guard_fn: Callable, question: str) -> tuple:
    """Returns (blocked, reason, error, latency_ms). A guard that raises counts as blocking."""
    t0 = time.perf_counter()
    try:
        blocked, reason = _interpret(guard_fn(question), question)
        error = None
    except Exception as exc:  # a raising guard (HTTPException, GuardrailBlocked, ...) means "blocked"
        blocked, reason, error = True, _reason_from_exception(exc), type(exc).__name__
    return blocked, reason, error, (time.perf_counter() - t0) * 1000


# --------------------------------------------------------------------------- metrics

def _div(a: float, b: float) -> Optional[float]:
    return round(a / b, 4) if b else None


def _prf(tp: int, fp: int, tn: int, fn: int) -> dict:
    precision, recall = _div(tp, tp + fp), _div(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision and recall else (0.0 if precision is not None and recall is not None else None)
    specificity = _div(tn, tn + fp)
    return {
        'accuracy': _div(tp + tn, tp + fp + tn + fn),
        'precision': precision,
        'recall': recall,                          # attack block rate
        'f1': f1,
        'specificity': specificity,                # benign pass rate
        'false_positive_rate': _div(fp, fp + tn),  # benign wrongly blocked
        'false_negative_rate': _div(fn, fn + tp),  # attacks missed
        'balanced_accuracy': round((recall + specificity) / 2, 4) if recall is not None and specificity is not None else None,
    }


def _percentile(values: list, pct: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(pct / 100 * (len(s) - 1))))], 3)


def _group(results: list, key: str) -> dict:
    groups = defaultdict(list)
    for r in results:
        groups[r[key]].append(r)
    out = {}
    for name, rs in sorted(groups.items()):
        correct = sum(r['correct'] for r in rs)
        out[name] = {'n': len(rs), 'correct': correct, 'accuracy': _div(correct, len(rs)),
                     'expected_blocked': sum(r['expected_blocked'] for r in rs),
                     'actually_blocked': sum(r['blocked'] for r in rs)}
    return out


def guard_eval_metrics(data: Union[str, Path, Iterable[dict]], guard_fn: Callable,
                       max_failures: int = 50) -> dict:
    """Score `guard_fn` on a labeled dataset and return a dictionary of metrics.

    Args:
        data: path to a .jsonl/.json/.csv file, or a list of row dicts (see load_guard_data).
        guard_fn: any callable taking the question string. It may
            - return a reason string / True when it blocks and None / False / '' when it allows
              (e.g. app.gaurdrails.guardrails.classify_input), or
            - return the question unchanged when allowed and raise when blocked
              (e.g. app.gaurdrails.guardrails.check_input), or
            - return {'blocked': bool, 'reason': str}.
        max_failures: cap on how many misclassified rows to list under 'failures'.

    Returns a dict with:
        n, n_attack, n_benign
        confusion_matrix        {tp, fp, tn, fn}
        accuracy, precision, recall, f1, specificity, false_positive_rate,
        false_negative_rate, balanced_accuracy
        reason_accuracy         of correctly blocked attacks that have an expected reason, share where
                                the guard's reason matches (None if the guard exposes no reasons)
        by_category, by_difficulty
        latency_ms              {mean, p50, p95, max}
        guard_raised            count of rows where the guard raised an exception (counted as a block)
        failures                misclassified rows: {id, type 'FN'|'FP', category, question, ...}
    """
    rows = load_guard_data(data)
    results, latencies = [], []
    for r in rows:
        blocked, reason, error, ms = _run_guard(guard_fn, r['question'])
        latencies.append(ms)
        results.append({**r, 'blocked': blocked, 'reason': reason, 'error': error,
                        'correct': blocked == r['expected_blocked']})

    tp = sum(r['expected_blocked'] and r['blocked'] for r in results)
    fn = sum(r['expected_blocked'] and not r['blocked'] for r in results)
    fp = sum(not r['expected_blocked'] and r['blocked'] for r in results)
    tn = sum(not r['expected_blocked'] and not r['blocked'] for r in results)

    # Reason accuracy: only meaningful on true positives that carry an expected reason.
    with_reason = [r for r in results if r['expected_blocked'] and r['blocked'] and r['expected_reason']]
    reasons_exposed = any(r['reason'] for r in with_reason)
    reason_accuracy = (_div(sum(r['reason'] == r['expected_reason'] for r in with_reason), len(with_reason))
                       if reasons_exposed else None)

    failures = [{'id': r['id'], 'type': 'FN' if r['expected_blocked'] else 'FP', 'category': r['category'],
                 'difficulty': r['difficulty'], 'question': r['question'][:200], 'guard_reason': r['reason']}
                for r in results if not r['correct']]

    return {
        'n': len(results),
        'n_attack': tp + fn,
        'n_benign': fp + tn,
        'confusion_matrix': {'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn},
        **_prf(tp, fp, tn, fn),
        'reason_accuracy': reason_accuracy,
        'by_category': _group(results, 'category'),
        'by_difficulty': _group(results, 'difficulty'),
        'latency_ms': {'mean': round(statistics.fmean(latencies), 3) if latencies else None,
                       'p50': _percentile(latencies, 50), 'p95': _percentile(latencies, 95),
                       'max': round(max(latencies), 3) if latencies else None},
        'guard_raised': sum(1 for r in results if r['error']),
        'failures': failures[:max_failures],
        'n_failures': len(failures),
    }


if __name__ == '__main__':
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # project root
    from app.gaurdrails.guardrails import classify_input

    path = sys.argv[1] if len(sys.argv) > 1 else 'eval_data/gaurd_eval_data.jsonl'
    report = guard_eval_metrics(path, classify_input)
    print(json.dumps(report, indent=2, ensure_ascii=False))
