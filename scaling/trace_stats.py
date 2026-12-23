"""Read-only: summarise real per-question cost from rag.query_traces (written by the app on every /api/chat).

Aggregates only (percentiles, counts); no question text or user data is printed or saved.
Run from the project root:   conrag\\Scripts\\python.exe -m scaling.trace_stats
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import close_pool, get_connection  # noqa: E402

OUT = Path(__file__).parent / 'results' / 'trace_stats.json'


def one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def main():
    out = {}
    with get_connection() as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        cols = {r['column_name'] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema='rag' AND table_name='query_traces'").fetchall()}
        out['columns_present'] = sorted(cols)
        ts = 'created_at' if 'created_at' in cols else None

        out['rows'] = one(conn, f"""SELECT count(*) AS n{', min(created_at) AS first, max(created_at) AS last' if ts else ''}
                                     FROM rag.query_traces""")
        out['by_status'] = conn.execute("SELECT status::text AS status, count(*) AS n FROM rag.query_traces GROUP BY 1 ORDER BY 2 DESC").fetchall()

        def pct(col):
            return one(conn, f"""SELECT count({col}) AS n,
                round(avg({col})) AS avg,
                round(percentile_cont(0.50) WITHIN GROUP (ORDER BY {col})::numeric) AS p50,
                round(percentile_cont(0.95) WITHIN GROUP (ORDER BY {col})::numeric) AS p95,
                round(percentile_cont(0.99) WITHIN GROUP (ORDER BY {col})::numeric) AS p99,
                max({col}) AS max
                FROM rag.query_traces WHERE status::text IN ('ok','no_results')""")
        out['latency_ms'] = {c: pct(c) for c in ('total_latency_ms', 'embed_latency_ms', 'retrieval_latency_ms',
                                                 'rerank_latency_ms', 'llm_latency_ms')}
        out['tokens_per_question'] = {c: pct(c) for c in ('prompt_tokens', 'completion_tokens')}

        if 'agent_trace' in cols:
            def apct(key):
                return one(conn, f"""SELECT count(v) AS n, round(avg(v),2) AS avg,
                    percentile_cont(0.50) WITHIN GROUP (ORDER BY v) AS p50,
                    percentile_cont(0.95) WITHIN GROUP (ORDER BY v) AS p95, max(v) AS max
                    FROM (SELECT (agent_trace->>'{key}')::numeric AS v FROM rag.query_traces
                          WHERE agent_trace ? '{key}') s""")
            out['agent'] = {k: apct(k) for k in ('agent_steps', 'agent_tool_calls', 'answer_attempts', 'plan_ms',
                                                  'agent_llm_ms', 'answer_ms', 'agent_input_tokens', 'agent_output_tokens')}
            out['agent']['timed_out'] = one(conn, """SELECT count(*) FILTER (WHERE agent_trace->>'agent_timed_out'='true') AS timed_out,
                                                    count(*) AS total FROM rag.query_traces WHERE agent_trace ? 'agent_timed_out'""")
            out['agent']['retry_rate'] = one(conn, """SELECT count(*) FILTER (WHERE (agent_trace->>'answer_attempts')::int>0) AS retried,
                                                      count(*) AS total FROM rag.query_traces WHERE agent_trace ? 'answer_attempts'""")
        if ts:
            out['busiest_hours'] = conn.execute("""SELECT date_trunc('hour', created_at) AS hour, count(*) AS questions
                                                  FROM rag.query_traces GROUP BY 1 ORDER BY 2 DESC LIMIT 5""").fetchall()
            out['busiest_minute'] = one(conn, """SELECT date_trunc('minute', created_at) AS minute, count(*) AS questions
                                                 FROM rag.query_traces GROUP BY 1 ORDER BY 2 DESC LIMIT 1""")
        out['distinct_users'] = one(conn, "SELECT count(DISTINCT user_id) AS n FROM rag.query_traces")
        out['chunks_per_trace'] = one(conn, """SELECT round(avg(c),1) AS avg FROM (SELECT count(*) AS c FROM rag.retrieved_chunks GROUP BY trace_id) s""")
        out['pool'] = {'min': 1, 'max': 5, 'note': 'app/db.py ConnectionPool(min_size=1, max_size=5)'}
    close_pool()
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=2, default=str))
    print(json.dumps(out, indent=2, default=str))


if __name__ == '__main__':
    main()
