import uuid
from dataclasses import dataclass
from pathlib import Path as FsPath
from fastapi import FastAPI, HTTPException, Path, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from app.config import settings
from app.db import get_connection
from app.gaurdrails.guardrails import classify_input
from app.memory import ensure_user, ensure_conversation, history, save_turn, save_trace, list_messages
from app import vector
from app.rag import chat
from worker.ingest import DEFAULT_TENANT, delete_page, ingest_page

BASE = FsPath(__file__).resolve().parent
app = FastAPI(title='Confluence RAG', docs_url='/api/docs')
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')
templates = Jinja2Templates(directory=BASE / 'templates')


@app.on_event('startup')
def _warm_models():
    """Load the BGE embedder/reranker in the background so the first request isn't slow."""
    import logging, threading
    from app.models import warmup
    def run():
        try: warmup()
        except Exception: logging.getLogger(__name__).exception('Model warmup failed')
    threading.Thread(target=run, daemon=True).start()


@dataclass(frozen=True)
class Principal:
    """Single-workspace demo identity. Matches the ACL fields written by worker.ingest."""
    tenant: str = DEFAULT_TENANT
    subject: str = 'demo-user'
    groups: tuple = ('workspace',)


class Ask(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    conversation_id: uuid.UUID | None = None


class Ingest(BaseModel):
    page_id: str = Field(pattern=r'^\d{1,20}$')
    force: bool = False


class Feedback(BaseModel):
    message_id: int
    trace_id: uuid.UUID | None = None
    rating: int = Field(ge=-1, le=1)
    reason: str | None = Field(default=None, pattern='^(wrong_answer|not_found|outdated|other)$')
    comment: str = Field(default='', max_length=500)


@app.get('/', response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse('index.html', {'request': request, 'region': settings().aws_region})


@app.get('/health/live')
def live():
    return {'status': 'alive'}


@app.get('/health/ready')
def ready():
    try:
        with get_connection() as conn:
            conn.execute('SELECT 1').fetchone()
        return {'status': 'ready'}
    except Exception as exc:
        raise HTTPException(503, 'Database unavailable') from exc


@app.post('/api/documents/ingest')
def ingest(body: Ingest):
    """Fetch a Confluence page by id, then chunk, embed and index it."""
    try:
        return ingest_page(body.page_id, tenant=DEFAULT_TENANT, force=body.force)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception('Ingest failed for page %s', body.page_id)
        raise HTTPException(502, 'Ingestion failed. Check server logs and document status.') from exc


@app.delete('/api/documents/{page_id}')
def delete_document_endpoint(page_id: str = Path(pattern=r'^\d{1,20}$')):
    """Mark a page deleted and remove its vectors from Pinecone."""
    try:
        return delete_page(page_id, tenant=DEFAULT_TENANT)
    except Exception as exc:
        raise HTTPException(502, 'Delete failed. Check server logs.') from exc


@app.get('/api/documents')
def documents():
    with get_connection() as conn:
        rows = conn.execute('''SELECT document_id, confluence_page_id, space_key, title, url, status::text AS status,
                                      chunk_count, confluence_version, ingested_at
                               FROM rag.documents WHERE status <> 'deleted'
                               ORDER BY created_at DESC LIMIT 100''').fetchall()
    return {'documents': rows}


@app.post('/api/chat')
def ask(body: Ask):
    p = Principal()
    reason = classify_input(body.question)
    if reason:
        raise HTTPException(400, f'Input guardrail blocked this request ({reason}).')
    conversation_id = body.conversation_id or uuid.uuid4()
    user_id = ensure_user(p.subject)
    ensure_conversation(conversation_id, user_id, body.question)
    result = chat(p, body.question, history(conversation_id))
    if result['answer'] == 'The response was blocked by the sensitive-data output guardrail.':
        result.update(status='guardrail_blocked', sources=[])
    trace = result.pop('trace', {})
    user_msg_id, message_id = save_turn(conversation_id, body.question, result['answer'], result['sources'])
    trace_id = save_trace(conversation_id, user_id, user_msg_id, message_id, body.question,
                          result['answer'], result['status'], trace)
    return {**result, 'conversation_id': str(conversation_id), 'message_id': message_id,
            'trace_id': str(trace_id) if trace_id else None}


@app.get('/api/conversations/{conversation_id}/messages')
def conversation_messages(conversation_id: uuid.UUID):
    return {'conversation_id': str(conversation_id), 'messages': list_messages(conversation_id)}


@app.post('/api/feedback')
def feedback(body: Feedback):
    user_id = ensure_user(Principal().subject)
    with get_connection() as conn:
        conn.execute('''INSERT INTO rag.feedback(message_id, trace_id, user_id, rating, reason, comment)
                        VALUES (%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (message_id, user_id) DO UPDATE
                        SET rating=EXCLUDED.rating, reason=EXCLUDED.reason, comment=EXCLUDED.comment''',
                     (body.message_id, body.trace_id, user_id, body.rating, body.reason, body.comment))
    return {'saved': True}


class VectorRecord(BaseModel):
    id: str = Field(min_length=1, max_length=512)
    values: list[float] = Field(min_length=1)
    metadata: dict = Field(default_factory=dict)


class UpsertBody(BaseModel):
    tenant: str = Field(default=DEFAULT_TENANT, min_length=1, max_length=64)
    records: list[VectorRecord] = Field(min_length=1, max_length=100)


class SearchBody(BaseModel):
    tenant: str = Field(default=DEFAULT_TENANT, min_length=1, max_length=64)
    vector: list[float] = Field(min_length=1)
    groups: list[str] = Field(default_factory=list)
    owner: str = ''
    limit: int = Field(default=5, ge=1, le=50)


def _pinecone_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        raise HTTPException(502, 'Pinecone request failed. Check server logs.') from exc


@app.get('/api/pinecone/namespaces', tags=['pinecone'])
def pinecone_namespaces():
    return {'namespaces': _pinecone_call(vector.list_namespaces)}


@app.get('/api/pinecone/indexes', tags=['pinecone'])
def pinecone_indexes():
    return {'indexes': _pinecone_call(vector.list_indexes)}


@app.get('/api/pinecone/projects', tags=['pinecone'])
def pinecone_projects():
    return {'projects': _pinecone_call(vector.list_projects)}


@app.post('/api/pinecone/upsert', tags=['pinecone'])
def pinecone_upsert(body: UpsertBody):
    records = [r.model_dump() for r in body.records]
    result = _pinecone_call(vector.upsert, body.tenant, records)
    return {'upserted_count': getattr(result, 'upserted_count', len(records)),
            'namespace': vector.namespace(body.tenant)}


@app.post('/api/pinecone/search', tags=['pinecone'])
def pinecone_search(body: SearchBody):
    hits = _pinecone_call(vector.search, body.tenant, body.vector, body.groups, body.owner, body.limit)
    return {'namespace': vector.namespace(body.tenant), 'matches': hits}


@app.get('/api/admin/metrics')
def metrics():
    with get_connection() as conn:
        docs = conn.execute('SELECT status::text AS status, count(*) AS total FROM rag.documents GROUP BY status').fetchall()
        fb = conn.execute('SELECT rating, count(*) AS total FROM rag.feedback GROUP BY rating').fetchall()
    return {'documents': docs, 'feedback': fb}
