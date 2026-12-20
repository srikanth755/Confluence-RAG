"""Concurrency test for the PostgreSQL pool (max_size=5).

Fires N concurrent workers (default 4) that each borrow a connection and run
a query that holds it for --hold seconds (pg_sleep). If the pool really serves
them in parallel, wall time stays close to --hold instead of N * --hold.

Run from the project root (Confluence-RAG):
    python -m scripts.test_db_concurrency
    python -m scripts.test_db_concurrency --calls 7 --hold 1   # exceed max_size to see queuing
"""
import argparse
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import close_pool, get_pool  # noqa: E402


def worker(idx: int, hold: float, barrier: threading.Barrier) -> dict:
    pool = get_pool()
    barrier.wait()  # release all workers at the same moment
    t0 = time.perf_counter()
    try:
        with pool.connection() as conn:
            t_acquired = time.perf_counter()
            row = conn.execute("SELECT pg_backend_pid() AS pid, pg_sleep(%s)", (hold,)).fetchone()
            t_done = time.perf_counter()
        t_released = time.perf_counter()
        return {
            "id": idx,
            "ok": True,
            "pid": row["pid"],
            "acquire": t_acquired - t0,
            "query": t_done - t_acquired,
            "total": t_released - t0,
        }
    except Exception as exc:  # report failures instead of crashing the run
        return {"id": idx, "ok": False, "error": repr(exc), "total": time.perf_counter() - t0}


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def summarize(name: str, values: list[float]) -> None:
    ms = [v * 1000 for v in values]
    print(
        f"  {name:<14} min={min(ms):8.1f}  mean={statistics.mean(ms):8.1f}  "
        f"p50={pct(ms, 50):8.1f}  p95={pct(ms, 95):8.1f}  max={max(ms):8.1f}  (ms)"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--calls", type=int, default=4, help="concurrent calls (default 4)")
    ap.add_argument("--hold", type=float, default=0.5, help="seconds each query holds its connection")
    args = ap.parse_args()

    # Warm up: create the pool once (lru_cache isn't safe against racing first calls)
    t = time.perf_counter()
    pool = get_pool()
    print(f"Pool ready in {(time.perf_counter() - t) * 1000:.0f} ms "
          f"(min_size={pool.min_size}, max_size={pool.max_size})")
    with pool.connection() as conn:  # one warm query so first-call overhead isn't measured
        conn.execute("SELECT 1")

    print(f"\nRunning {args.calls} concurrent calls, each holding a connection {args.hold}s...\n")
    barrier = threading.Barrier(args.calls)
    wall0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.calls) as ex:
        futures = [ex.submit(worker, i, args.hold, barrier) for i in range(args.calls)]
        results = [f.result() for f in futures]
    wall = time.perf_counter() - wall0

    ok = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]

    print("Per-call results:")
    for r in results:
        if r["ok"]:
            print(f"  call {r['id']}: pid={r['pid']}  acquire={r['acquire']*1000:7.1f} ms  "
                  f"query={r['query']*1000:7.1f} ms  total={r['total']*1000:7.1f} ms")
        else:
            print(f"  call {r['id']}: FAILED after {r['total']*1000:.1f} ms -> {r['error']}")

    print("\nSummary:")
    print(f"  calls ok/failed   : {len(ok)}/{len(failed)}")
    if ok:
        print(f"  distinct backends : {len({r['pid'] for r in ok})} (distinct connections used)")
        summarize("acquire wait", [r["acquire"] for r in ok])
        summarize("query", [r["query"] for r in ok])
        summarize("total latency", [r["total"] for r in ok])
    print(f"  wall time         : {wall*1000:.1f} ms")
    print(f"  throughput        : {len(ok) / wall:.2f} calls/s")
    serial = args.calls * args.hold
    print(f"  serial estimate   : {serial*1000:.0f} ms -> speedup x{serial / wall:.2f}")

    stats = pool.get_stats()
    keys = ("pool_min", "pool_max", "pool_size", "pool_available", "requests_num",
            "requests_queued", "requests_wait_ms", "usage_ms", "connections_num")
    print("\nPool stats:")
    for k in keys:
        if k in stats:
            print(f"  {k:<18}: {stats[k]}")

    close_pool()


if __name__ == "__main__":
    main()
