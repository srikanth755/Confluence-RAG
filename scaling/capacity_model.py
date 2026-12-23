"""Load estimate for 200 users: Little's law (concurrent = arrivals/s x seconds per question) and what each
scenario demands from every dependency. Inputs are the ASSUMPTIONS below plus measured numbers from results/.

    conrag\\Scripts\\python.exe -m scaling.capacity_model
Edit ASSUMPTIONS to match what you know about real usage; everything else is derived.
"""
import json
from pathlib import Path

RES = Path(__file__).parent / 'results'

ASSUMPTIONS = {
    'registered_users': 200,
    'seconds_per_question': 34.0,      # median of 38 sequential questions in reports/ragas_full_run.log (no load)
    # Counted from the code (app/graph.py, app/agent_tools.py, app/agent_planner.py, app/aws.py):
    'converse_calls_per_question': {'min': 6, 'typical': 8, 'heavy': 16},   # plan + agent turns + 1 grade per search + answer + answer grade
    'searches_per_question': {'min': 1, 'typical': 1.5, 'heavy': 4},        # each = 1 embed + 1 Pinecone query + 1 rerank of 30 chunks
    'guardrail_calls_per_question': 2,                                       # input + output ApplyGuardrail
    'db_checkouts_per_question': 10,                                         # auth, conversation, history x2, ingested filter x searches, save_turn, save_trace x2
    'bedrock_requests_per_min_quota': 20,                                    # Service Quotas: Nova 2 Lite, us-east-1 (results/bedrock_quota.json)
}

# (name, share of users active in the window, questions per active user per hour)
SCENARIOS = [('normal busy hour', 0.30, 4), ('peak 15 minutes', 0.60, 10)]
STRESS_CONCURRENCY = 40   # your stated maximum


def main():
    a = ASSUMPTIONS
    probes = json.loads((RES / 'probes.json').read_text()) if (RES / 'probes.json').exists() else {}
    bge = probes.get('bge', {})
    rerank_cpu = (bge.get('rerank_single') or {}).get('cpu_s')
    embed_cpu = (bge.get('embed_single') or {}).get('cpu_s')
    W = a['seconds_per_question']
    rows = []
    for name, share, per_hour in SCENARIOS:
        q_per_min = a['registered_users'] * share * per_hour / 60
        rows.append((name, q_per_min))
    rows.append((f'stress: {STRESS_CONCURRENCY} concurrent', STRESS_CONCURRENCY / W * 60))

    out = []
    for name, qpm in rows:
        r = {'scenario': name, 'questions_per_min': round(qpm, 1), 'concurrent_questions': round(qpm / 60 * W, 1)}
        for k in ('typical', 'heavy'):
            r[f'bedrock_converse_rpm_{k}'] = round(qpm * a['converse_calls_per_question'][k])
        r['bedrock_quota_rpm'] = a['bedrock_requests_per_min_quota']
        r['quota_multiple_needed_typical'] = round(r['bedrock_converse_rpm_typical'] / a['bedrock_requests_per_min_quota'], 1)
        r['max_questions_per_min_at_quota'] = round(a['bedrock_requests_per_min_quota'] / a['converse_calls_per_question']['typical'], 1)
        r['guardrail_calls_per_min'] = round(qpm * a['guardrail_calls_per_question'])
        r['pinecone_queries_per_s'] = round(qpm / 60 * a['searches_per_question']['typical'], 2)
        r['db_checkouts_per_s'] = round(qpm / 60 * a['db_checkouts_per_question'], 1)
        if rerank_cpu is not None:
            cpu_per_q = a['searches_per_question']['typical'] * (rerank_cpu + (embed_cpu or 0))
            r['cpu_seconds_per_question_measured_here'] = round(cpu_per_q, 1)
            r['cores_busy_if_this_cpu'] = round(qpm / 60 * cpu_per_q, 1)
        out.append(r)
    (RES / 'capacity_model.json').write_text(json.dumps({'assumptions': a, 'scenarios': out}, indent=2))
    print(json.dumps({'assumptions': a, 'scenarios': out}, indent=2))


if __name__ == '__main__':
    main()
