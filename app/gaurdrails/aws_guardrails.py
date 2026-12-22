"""Amazon Bedrock Guardrails via the standalone ApplyGuardrail API.

Disabled (returns None / 'NONE') when BEDROCK_GUARDRAIL_ID is not set, so the app keeps working
with the regex guardrails alone. Create the guardrail with scripts/create_guardrail.py.
"""
import logging
from functools import lru_cache

from app.aws import client
from app.config import settings

log = logging.getLogger(__name__)


def enabled() -> bool:
    return bool(settings().bedrock_guardrail_id)


def _apply(text: str, source: str) -> dict:
    s = settings()
    return client('bedrock-runtime').apply_guardrail(
        guardrailIdentifier=s.bedrock_guardrail_id,
        guardrailVersion=s.bedrock_guardrail_version or 'DRAFT',
        source=source,  # 'INPUT' or 'OUTPUT'
        content=[{'text': {'text': text}}],
    )


def _reason(resp: dict) -> str:
    """Name the policies that fired, e.g. 'contentPolicy:PROMPT_ATTACK,sensitiveInformationPolicy'."""
    found = []
    for assessment in resp.get('assessments', []):
        for policy, body in assessment.items():
            if policy == 'invocationMetrics' or not body:
                continue
            types = []
            if isinstance(body, dict):
                for items in body.values():
                    if isinstance(items, list):
                        types += [i.get('type') or i.get('name') for i in items
                                  if isinstance(i, dict) and i.get('action') in ('BLOCKED', 'ANONYMIZED')]
            found.append(policy + (':' + '/'.join(sorted({t for t in types if t})) if types else ''))
    return ','.join(found) or 'bedrock_guardrail'


def _check(text: str, source: str) -> str | None:
    """Return a reason string if Bedrock blocked the text, else None."""
    if not enabled() or not (text or '').strip():
        return None
    try:
        resp = _apply(text, source)
    except Exception as exc:  # network, throttling, IAM, bad guardrail id...
        log.warning('Bedrock guardrail (%s) failed: %s', source, exc)
        if settings().guardrail_fail_open:
            return None
        return 'bedrock_guardrail_unavailable'
    if resp.get('action') == 'GUARDRAIL_INTERVENED':
        return _reason(resp)
    return None


@lru_cache(maxsize=256)
def check_input(question: str) -> str | None:
    """Cached: the API route and the graph both screen the same question, so only one call is made."""
    return _check(question, 'INPUT')


def check_output(answer: str) -> str | None:
    return _check(answer, 'OUTPUT')
