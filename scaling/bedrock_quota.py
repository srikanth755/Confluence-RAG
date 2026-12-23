"""Read-only: print the Bedrock Service Quotas that apply to the chat model (requests/min, tokens/min).
    conrag\\Scripts\\python.exe -m scaling.bedrock_quota
"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import boto3
from app.config import settings

s = settings()
kw = {'region_name': s.aws_region}
if s.aws_access_key_id:
    kw.update(aws_access_key_id=s.aws_access_key_id, aws_secret_access_key=s.aws_secret_access_key)
sq = boto3.client('service-quotas', **kw)
model = (s.bedrock_chat_model or '').lower()
want = ['nova 2 lite'] if 'nova-2-lite' in model else [model.split('.')[-1].split(':')[0].replace('-', ' ')]
found = []
try:
    for page in sq.get_paginator('list_service_quotas').paginate(ServiceCode='bedrock'):
        for q in page['Quotas']:
            n = q['QuotaName'].lower()
            if any(w in n for w in want) and ('per minute' in n or 'per day' in n or 'concurrent' in n):
                found.append({'name': q['QuotaName'], 'value': q['Value'], 'adjustable': q['Adjustable'], 'code': q['QuotaCode']})
except Exception as e:
    found = [{'error': f'{type(e).__name__}: {str(e)[:200]}'}]
print(json.dumps({'model': s.bedrock_chat_model, 'region': s.aws_region, 'quotas': found}, indent=2))
out = Path(__file__).parent / 'results' / 'bedrock_quota.json'
out.parent.mkdir(exist_ok=True); out.write_text(json.dumps(found, indent=2))
