"""Check that concurrent rerank() calls no longer fail with 'Already borrowed' and fall back to vector order.

A call that really reranked sets hit['rerank_score']; the silent fallback does not. Uses tiny inputs so it is fast.
    conrag\\Scripts\\python.exe -m scaling.verify_rerank_lock            # with the fix in app/models.py
    conrag\\Scripts\\python.exe -m scaling.verify_rerank_lock --unlocked # lock bypassed, reproduces the bug
Results go to scaling/results/rerank_lock_check.json (merged by mode).
"""
import argparse
import contextlib
import json
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.getLogger('opentelemetry').setLevel(logging.CRITICAL)

from app import models  # noqa: E402

OUT = Path(__file__).parent / 'results' / 'rerank_lock_check.json'
TEXTS = ['Remote work requests are approved by the line manager in the HR portal.',
         'Laptops are shipped within five working days of approval.',
         'The cafeteria opens at 8am and closes at 3pm on weekdays.',
         'Expense reports must be filed within 30 days of the purchase date.']


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--unlocked', action='store_true')
    ap.add_argument('--threads', type=int, default=8)
    ap.add_argument('--rounds', type=int, default=3)
    a = ap.parse_args()
    if a.unlocked:
        models._rerank_lock = contextlib.nullcontext()
    models._reranker()
    models.rerank('warmup', [{'id': 'w', 'score': 1, 'metadata': {'text': t}} for t in TEXTS], 2)

    failed, done = [], []
    log_hits = []

    class Catch(logging.Handler):
        def emit(self, record):
            if 'Reranker failed' in record.getMessage():
                log_hits.append(1)
    models.log.addHandler(Catch())

    def call(_):
        hits = [{'id': f'c{i}', 'score': 0.5, 'metadata': {'text': t}} for i, t in enumerate(TEXTS)]
        out = models.rerank('Who approves remote work?', hits, 4)
        done.append(1)
        if not all('rerank_score' in h for h in out):
            failed.append(1)
        return out[0]['id']

    t0 = time.perf_counter()
    n = a.threads * a.rounds
    barrier_calls = list(range(n))
    with ThreadPoolExecutor(max_workers=a.threads) as ex:
        top = list(ex.map(call, barrier_calls))
    wall = time.perf_counter() - t0
    res = {'mode': 'unlocked' if a.unlocked else 'locked', 'threads': a.threads, 'calls': n, 'completed': len(done),
           'silent_fallbacks': len(failed), 'logged_reranker_failed': len(log_hits), 'wall_s': round(wall, 1),
           'top_hit_agrees_with_best_passage': sum(1 for t in top if t == 'c0'), 'time': time.strftime('%Y-%m-%d %H:%M:%S')}
    print(json.dumps(res))
    OUT.parent.mkdir(exist_ok=True)
    allr = json.loads(OUT.read_text()) if OUT.exists() else {}
    allr[res['mode']] = res
    OUT.write_text(json.dumps(allr, indent=2))


if __name__ == '__main__':
    main()
