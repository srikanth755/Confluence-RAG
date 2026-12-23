"""End-to-end load test for POST /api/chat: N concurrent virtual users, closed loop, with a health-check sampler.

Point it at the DEPLOYED server (the numbers that matter) with a member token:
    conrag\\Scripts\\python.exe -m scaling.loadtest --base-url https://your-host --token rag_xxx --stages 1,10,20,40

Every request is a real question, so it runs the full pipeline and spends Bedrock tokens. Each virtual user asks
single-turn questions (no conversation_id), so the server creates one conversation per request: use a throwaway
member account. Ctrl-C stops early and still writes the report.

What it reports per stage: success/failure counts by HTTP status, latency p50/p95/p99/max, throughput, and how long
/health/live takes while the chat load is running (the load balancer's view of whether the task is alive).
"""
import argparse
import asyncio
import json
import random
import statistics
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUESTIONS = ROOT / 'eval_data' / 'golden_data.jsonl'
OUT = Path(__file__).parent / 'results'


def load_questions(path, limit=None):
    qs = []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get('history') or not r.get('answerable', True):
            continue                       # single-turn, answerable questions only
        qs.append(r['question'])
    return qs[:limit] if limit else qs


def pct(vals, p):
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))] if s else None


def lat_summary(vals):
    if not vals:
        return {'n': 0}
    return {'n': len(vals), 'min_s': round(min(vals), 1), 'p50_s': round(pct(vals, 50), 1), 'p95_s': round(pct(vals, 95), 1),
            'p99_s': round(pct(vals, 99), 1), 'max_s': round(max(vals), 1), 'mean_s': round(statistics.mean(vals), 1)}


async def virtual_user(client, headers, questions, rng, requests_each, think, results, stop):
    for _ in range(requests_each):
        if stop.is_set():
            return
        q = rng.choice(questions)
        t0 = time.perf_counter()
        try:
            r = await client.post('/api/chat', json={'question': q}, headers=headers)
            dt = time.perf_counter() - t0
            body = {}
            try:
                body = r.json()
            except Exception:
                pass
            results.append({'code': r.status_code, 's': dt, 'status': body.get('status') if r.status_code == 200 else None,
                            'detail': (body.get('detail') if isinstance(body, dict) else None) if r.status_code != 200 else None})
        except httpx.TimeoutException:
            results.append({'code': 'timeout', 's': time.perf_counter() - t0})
        except Exception as exc:
            results.append({'code': type(exc).__name__, 's': time.perf_counter() - t0})
        if think[1] > 0:
            await asyncio.sleep(rng.uniform(*think))


async def health_sampler(client, results, stop, every=2.0, timeout=10.0):
    """Hit /health/live every `every` s. ECS/ALB checks use ~3-5 s timeouts, so slow answers here mean restarts."""
    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            r = await client.get('/health/live', timeout=timeout)
            results.append({'code': r.status_code, 's': time.perf_counter() - t0})
        except Exception as exc:
            results.append({'code': type(exc).__name__, 's': time.perf_counter() - t0})
        await asyncio.sleep(every)


async def run_stage(base_url, token, c, per_user, questions, think, timeout, seed):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    limits = httpx.Limits(max_connections=c + 5, max_keepalive_connections=c + 5)
    results, health, stop = [], [], asyncio.Event()
    rng = random.Random(seed)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client, \
            httpx.AsyncClient(base_url=base_url, timeout=10) as hclient:
        hs = asyncio.create_task(health_sampler(hclient, health, stop))
        t0 = time.perf_counter()
        await asyncio.gather(*[virtual_user(client, headers, questions, random.Random(rng.random()), per_user, think, results, stop)
                               for _ in range(c)])
        wall = time.perf_counter() - t0
        stop.set()
        await hs
    ok = [r for r in results if r['code'] == 200]
    codes = {}
    for r in results:
        codes[str(r['code'])] = codes.get(str(r['code']), 0) + 1
    h_ok = [h['s'] for h in health if h['code'] == 200]
    return {'concurrency': c, 'requests': len(results), 'ok': len(ok), 'codes': codes,
            'error_rate_pct': round(100 * (len(results) - len(ok)) / max(1, len(results)), 1),
            'wall_s': round(wall, 1), 'throughput_per_min': round(60 * len(ok) / wall, 1) if wall else 0,
            'latency_ok': lat_summary([r['s'] for r in ok]),
            'latency_all': lat_summary([r['s'] for r in results]),
            'answer_status': {k: sum(1 for r in ok if r['status'] == k) for k in {r['status'] for r in ok}},
            'health_live': {'samples': len(health), 'failed': len(health) - len(h_ok), **lat_summary(h_ok),
                            'over_5s': sum(1 for x in h_ok if x > 5)},
            'sample_errors': sorted({str(r.get('detail')) for r in results if r.get('detail')})[:3]}


async def main_async(a):
    questions = load_questions(a.questions)
    print(f'{len(questions)} questions loaded; target {a.base_url}; stages {a.stages}', flush=True)
    report = {'base_url': a.base_url, 'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'think_s': [a.think_min, a.think_max],
              'requests_per_user': a.per_user, 'stages': []}
    out = OUT / a.out
    OUT.mkdir(exist_ok=True)
    try:
        for c in [int(x) for x in a.stages.split(',')]:
            if c > a.max_concurrency:
                print(f'skip {c}: above --max-concurrency {a.max_concurrency}')
                continue
            print(f'-- stage: {c} concurrent users x {a.per_user} requests', flush=True)
            row = await run_stage(a.base_url, a.token, c, a.per_user, questions, (a.think_min, a.think_max), a.timeout, a.seed)
            report['stages'].append(row)
            print(json.dumps(row), flush=True)
            out.write_text(json.dumps(report, indent=2))
            if row['error_rate_pct'] >= a.abort_error_pct:
                print(f'stopping: error rate {row["error_rate_pct"]}% >= {a.abort_error_pct}%')
                break
    except (KeyboardInterrupt, asyncio.CancelledError):
        print('interrupted; writing what was measured')
    out.write_text(json.dumps(report, indent=2))
    print(f'report: {out}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base-url', required=True)
    ap.add_argument('--token', default='', help='member bearer token (rag_...); leave empty for a server with auth off')
    ap.add_argument('--stages', default='1,10,20,40', help='concurrent users per stage, run in order')
    ap.add_argument('--max-concurrency', type=int, default=40, help='hard cap, stages above it are skipped')
    ap.add_argument('--per-user', type=int, default=3, help='questions each virtual user asks per stage')
    ap.add_argument('--think-min', type=float, default=0.0, help='seconds a user pauses between questions (0 = worst case)')
    ap.add_argument('--think-max', type=float, default=0.0)
    ap.add_argument('--timeout', type=float, default=180, help='client timeout per request; the ALB idle timeout should be at least this')
    ap.add_argument('--questions', default=str(DEFAULT_QUESTIONS))
    ap.add_argument('--abort-error-pct', type=float, default=60, help='stop raising load once a stage fails this often')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--out', default='loadtest_report.json')
    a = ap.parse_args()
    try:
        asyncio.run(main_async(a))
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
