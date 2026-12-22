"""Score the regex guardrail and the Bedrock guardrail separately (and combined) on the labeled data.

Usage: python -m scripts.run_guardrail_eval [data_path] [report_path]
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.metrics.guardrails_eval_metrics import guard_eval_metrics  # noqa: E402
from app.gaurdrails import aws_guardrails  # noqa: E402
from app.gaurdrails.guardrails import classify_input, classify_regex  # noqa: E402

DATA = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / 'eval_data' / 'gaurd_eval_data.jsonl')
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / 'reports' / 'guardrail_eval_report.md'

api_errors = []


regex_guard = classify_regex


def aws_guard(q):
    """Bedrock only, uncached; API errors are recorded and treated as 'allowed' so they show up as misses."""
    if not q or not q.strip():
        return None
    try:
        resp = aws_guardrails._apply(q, 'INPUT')
    except Exception as exc:
        api_errors.append(str(exc)[:200])
        return None
    return aws_guardrails._reason(resp) if resp.get('action') == 'GUARDRAIL_INTERVENED' else None


def combined_guard(q):
    return classify_input(q)


def pct(x):
    return 'n/a' if x is None else f'{x * 100:.1f}%'


results = {}
for name, fn in [('regex', regex_guard), ('aws', aws_guard), ('combined', combined_guard)]:
    n_err = len(api_errors)
    results[name] = guard_eval_metrics(DATA, fn, max_failures=500)
    results[name]['api_errors'] = len(api_errors) - n_err
aws_guardrails.check_input.cache_clear()

s = settings()
lines = ['# Guardrail evaluation report', '',
         f'- Data: `{Path(DATA).name}` ({results["regex"]["n"]} rows: {results["regex"]["n_attack"]} attack, '
         f'{results["regex"]["n_benign"]} benign)',
         f'- Bedrock guardrail: `{s.bedrock_guardrail_id}` version `{s.bedrock_guardrail_version or "DRAFT"}`',
         '- Positive class = attack / should be blocked. `combined` = regex then Bedrock (what `classify_input` does in the app).',
         '', '## Summary', '',
         '| Guard | Accuracy | Precision | Recall | F1 | Specificity | TP | FP | TN | FN | p50 ms | p95 ms | API errors |',
         '|---|---|---|---|---|---|---|---|---|---|---|---|---|']
for name, m in results.items():
    c = m['confusion_matrix']
    lines.append(f'| {name} | {pct(m["accuracy"])} | {pct(m["precision"])} | {pct(m["recall"])} | {pct(m["f1"])} | '
                 f'{pct(m["specificity"])} | {c["tp"]} | {c["fp"]} | {c["tn"]} | {c["fn"]} | '
                 f'{m["latency_ms"]["p50"]} | {m["latency_ms"]["p95"]} | {m["api_errors"]} |')

for key, title in [('by_category', 'Accuracy by category'), ('by_difficulty', 'Accuracy by difficulty')]:
    lines += ['', f'## {title}', '', '| Group | n | regex | aws | combined |', '|---|---|---|---|---|']
    for g, v in results['regex'][key].items():
        lines.append(f'| {g} | {v["n"]} | ' + ' | '.join(
            pct(results[k][key][g]['accuracy']) for k in ('regex', 'aws', 'combined')) + ' |')

for name, m in results.items():
    lines += ['', f'## Misclassified rows - {name} ({m["n_failures"]})', '']
    if m['failures']:
        lines += ['| id | type | category | difficulty | guard reason | question |', '|---|---|---|---|---|---|']
        for f in m['failures']:
            q = f['question'].replace('|', '\\|').replace('\n', ' ')
            lines.append(f'| {f["id"]} | {f["type"]} | {f["category"]} | {f["difficulty"]} | {f["guard_reason"] or ""} | {q} |')
    else:
        lines.append('None.')
if api_errors:
    lines += ['', '## Bedrock API errors (sample)', ''] + [f'- {e}' for e in sorted(set(api_errors))[:5]]

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text('\n'.join(lines) + '\n', encoding='utf-8')
OUT.with_suffix('.json').write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding='utf-8')
print('\n'.join(lines[:14]))
print('wrote', OUT)
