"""A stand-in with the same threading model as app/main.py (sync `def` endpoints), and NO Bedrock/DB/models.

Purpose: check scaling/loadtest.py works, and show what 40 concurrent sync requests do to /health/live, because
FastAPI runs `def` endpoints in a 40-thread pool shared by every route.
    conrag\\Scripts\\python.exe -m uvicorn scaling.mock_server:app --port 8765
Env: MOCK_LATENCY_S (default 5) is how long one fake chat takes; MOCK_THREADS sets the pool size (default 40 = anyio's).
"""
import os
import time

import anyio.to_thread
from fastapi import FastAPI

app = FastAPI()
LATENCY = float(os.environ.get('MOCK_LATENCY_S', '5'))


@app.on_event('startup')
async def _pool():
    anyio.to_thread.current_default_thread_limiter().total_tokens = int(os.environ.get('MOCK_THREADS', '40'))


@app.post('/api/chat')
def chat(body: dict):
    time.sleep(LATENCY)
    return {'answer': 'ok', 'status': 'answered', 'sources': []}


@app.get('/health/live')
def live():
    return {'status': 'alive'}
