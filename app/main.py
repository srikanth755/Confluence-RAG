import logging
import uuid
from pathlib import Path as FsPath
import psycopg
from psycopg_pool import PoolTimeout
from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from app.config import settings
from app.db import get_connection
from app.gaurdrails.guardrails import classify_input
from app import auth
from app.auth import Principal, current_principal, require_admin
from app.memory import (ConversationNotFound, MessageNotFound, check_feedback_target, ensure_conversation,
                        history, list_messages, save_trace, save_turn)
from app import vector
from app.rag import chat
from worker.ingest import DEFAULT_TENANT, delete_page, ingest_page

log = logging.getLogger(__name__)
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


@app.on_event('startup')
def _auth_startup():
    """Refuse to start with unsafe auth settings; create the admin row (retried lazily if the DB is down)."""
    auth.validate_startup_config()
    try:
        auth.bootstrap_admin()
    except Exception:
        log.exception('Admin bootstrap failed at startup; it will be retried on the first request')


_DB_ERRORS = (psycopg.Error, PoolTimeout)
_DB_DOWN = 'Service temporarily unavailable. Try again shortly.'


def _http_error(exc: Exception, upstream_message: str) -> HTTPException:
    """Map an internal failure to a client-safe error: 503 for the database, 502 for Bedrock/Pinecone/other."""
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, _DB_ERRORS):
        return HTTPException(503, _DB_DOWN)
    return HTTPException(502, upstream_message)


class Ask(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    conversation_id: uuid.UUID | None = None


class Ingest(BaseModel):
    page_id: str = Field(pattern=r'^\d{1,20}$')
    force: bool = False


class NewUser(BaseModel):
    external_id: str = Field(pattern=auth.EXTERNAL_ID_RE)
    display_name: str = Field(min_length=1, max_length=100)
    email: str | None = Field(default=None, max_length=254, pattern=r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class RotateToken(BaseModel):
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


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
def ingest(body: Ingest, _: Principal = Depends(require_admin)):
    """Fetch a Confluence page by id, then chunk, embed and index it."""
    try:
        return ingest_page(body.page_id, tenant=DEFAULT_TENANT, force=body.force)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception('Ingest failed for page %s', body.page_id)
        raise HTTPException(502, 'Ingestion failed. Check server logs and document status.') from exc


@app.delete('/api/documents/{page_id}')
def delete_document_endpoint(page_id: str = Path(pattern=r'^\d{1,20}$'), _: Principal = Depends(require_admin)):
    """Mark a page deleted and remove its vectors from Pinecone."""
    try:
        return delete_page(page_id, tenant=DEFAULT_TENANT)
    except Exception as exc:
        log.exception('Delete failed for page %s', page_id)
        raise HTTPException(502, 'Delete failed. Check server logs.') from exc


@app.get('/api/documents')
def documents(_: Principal = Depends(current_principal)):
    try:
        with get_connection() as conn:
            rows = conn.execute('''SELECT document_id, confluence_page_id, space_key, title, url, status::text AS status,
                                          chunk_count, confluence_version, ingested_at
                                   FROM rag.documents WHERE status <> 'deleted'
                                   ORDER BY created_at DESC LIMIT 100''').fetchall()
    except _DB_ERRORS as exc:
        log.exception('Listing documents failed')
        raise HTTPException(503, _DB_DOWN) from exc
    return {'documents': rows}


@app.get('/api/me')
def me(p: Principal = Depends(current_principal)):
    """Who am I? The UI uses this to show or hide admin-only views."""
    return {'user_id': str(p.user_id), 'subject': p.subject, 'display_name': p.display_name, 'role': p.role}


@app.post('/api/chat')
def ask(body: Ask, p: Principal = Depends(current_principal)):
    try:
        reason = classify_input(body.question)
    except Exception as exc:
        log.exception('Input guardrail failed')
        raise _http_error(exc, 'The safety check is unavailable. Try again shortly.') from exc
    if reason:
        raise HTTPException(400, f'Input guardrail blocked this request ({reason}).')

    conversation_id = body.conversation_id or uuid.uuid4()
    try:
        ensure_conversation(conversation_id, p.user_id, body.question)
    except ConversationNotFound as exc:
        raise HTTPException(404, 'Conversation not found.') from exc
    except Exception as exc:
        log.exception('Could not open conversation %s', conversation_id)
        raise _http_error(exc, 'Could not start the conversation.') from exc

    try:
        result = chat(p, body.question, history(conversation_id, p.user_id), input_checked=True)  # guardrail ran above
        if result['answer'] == 'The response was blocked by the sensitive-data output guardrail.':
            result.update(status='guardrail_blocked', sources=[])
        trace = result.pop('trace', {})
        user_msg_id, message_id = save_turn(conversation_id, body.question, result['answer'], result['sources'])
    except Exception as exc:
        log.exception('Chat failed for user %s in conversation %s', p.user_id, conversation_id)
        # Record the failure so it shows up in traces/metrics (save_trace never raises).
        save_trace(conversation_id, p.user_id, None, None, body.question, '', 'error', {},
                   error=f'{type(exc).__name__}: {str(exc)[:300]}', groups=p.groups)
        raise _http_error(exc, 'The assistant could not complete the request. Try again shortly.') from exc

    trace_id = save_trace(conversation_id, p.user_id, user_msg_id, message_id, body.question,
                          result['answer'], result['status'], trace, groups=p.groups)
    return {**result, 'conversation_id': str(conversation_id), 'message_id': message_id,
            'trace_id': str(trace_id) if trace_id else None}


@app.get('/api/conversations/{conversation_id}/messages')
def conversation_messages(conversation_id: uuid.UUID, p: Principal = Depends(current_principal)):
    try:
        messages = list_messages(conversation_id, p.user_id, is_admin=p.is_admin)
    except ConversationNotFound as exc:
        raise HTTPException(404, 'Conversation not found.') from exc
    except _DB_ERRORS as exc:
        log.exception('Reading conversation %s failed', conversation_id)
        raise HTTPException(503, _DB_DOWN) from exc
    return {'conversation_id': str(conversation_id), 'messages': messages}


@app.post('/api/feedback')
def feedback(body: Feedback, p: Principal = Depends(current_principal)):
    try:
        check_feedback_target(body.message_id, p.user_id, body.trace_id)
        with get_connection() as conn:
            conn.execute('''INSERT INTO rag.feedback(message_id, trace_id, user_id, rating, reason, comment)
                            VALUES (%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (message_id, user_id) DO UPDATE
                            SET rating=EXCLUDED.rating, reason=EXCLUDED.reason, comment=EXCLUDED.comment''',
                         (body.message_id, body.trace_id, p.user_id, body.rating, body.reason, body.comment))
    except MessageNotFound as exc:
        raise HTTPException(404, 'Message not found.') from exc
    except _DB_ERRORS as exc:
        log.exception('Saving feedback for message %s failed', body.message_id)
        raise HTTPException(503, _DB_DOWN) from exc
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
        log.exception('Pinecone request failed')
        raise HTTPException(502, 'Pinecone request failed. Check server logs.') from exc


@app.get('/api/pinecone/namespaces', tags=['pinecone'])
def pinecone_namespaces(_: Principal = Depends(require_admin)):
    return {'namespaces': _pinecone_call(vector.list_namespaces)}


@app.get('/api/pinecone/indexes', tags=['pinecone'])
def pinecone_indexes(_: Principal = Depends(require_admin)):
    return {'indexes': _pinecone_call(vector.list_indexes)}


@app.get('/api/pinecone/projects', tags=['pinecone'])
def pinecone_projects(_: Principal = Depends(require_admin)):
    return {'projects': _pinecone_call(vector.list_projects)}


@app.post('/api/pinecone/upsert', tags=['pinecone'])
def pinecone_upsert(body: UpsertBody, _: Principal = Depends(require_admin)):
    records = [r.model_dump() for r in body.records]
    result = _pinecone_call(vector.upsert, body.tenant, records)
    return {'upserted_count': getattr(result, 'upserted_count', len(records)),
            'namespace': vector.namespace(body.tenant)}


@app.post('/api/pinecone/search', tags=['pinecone'])
def pinecone_search(body: SearchBody, _: Principal = Depends(require_admin)):
    hits = _pinecone_call(vector.search, body.tenant, body.vector, body.groups, body.owner, body.limit)
    return {'namespace': vector.namespace(body.tenant), 'matches': hits}


@app.get('/api/admin/metrics')
def metrics(_: Principal = Depends(require_admin)):
    try:
        with get_connection() as conn:
            docs = conn.execute('SELECT status::text AS status, count(*) AS total FROM rag.documents GROUP BY status').fetchall()
            fb = conn.execute('SELECT rating, count(*) AS total FROM rag.feedback GROUP BY rating').fetchall()
    except _DB_ERRORS as exc:
        log.exception('Reading metrics failed')
        raise HTTPException(503, _DB_DOWN) from exc
    return {'documents': docs, 'feedback': fb}


# ---- admin: user management (the single admin creates and manages members) ----
def _no_store(response: Response) -> None:
    response.headers['Cache-Control'] = 'no-store'  # responses that carry a token must not be cached


@app.post('/api/admin/users', status_code=201, tags=['admin'])
def create_user(body: NewUser, response: Response, _: Principal = Depends(require_admin)):
    """Create a member. The token is returned once and cannot be read back."""
    _no_store(response)
    try:
        user, token = auth.create_member(body.external_id, body.display_name, body.email, body.expires_in_days)
    except auth.UserExists as exc:
        raise HTTPException(409, 'A user with this id or email already exists.') from exc
    except _DB_ERRORS as exc:
        log.exception('Creating user failed')
        raise HTTPException(503, _DB_DOWN) from exc
    return {'user': user, 'token': token}


@app.get('/api/admin/users', tags=['admin'])
def list_users(_: Principal = Depends(require_admin)):
    try:
        return {'users': auth.list_users()}
    except _DB_ERRORS as exc:
        log.exception('Listing users failed')
        raise HTTPException(503, _DB_DOWN) from exc


@app.post('/api/admin/users/{user_id}/rotate-token', tags=['admin'])
def rotate_user_token(response: Response, user_id: uuid.UUID, body: RotateToken = RotateToken(),
                      _: Principal = Depends(require_admin)):
    """Issue a new token for a member. The old token stops working immediately."""
    _no_store(response)
    try:
        user, token = auth.rotate_token(user_id, body.expires_in_days)
    except auth.UserNotFound as exc:
        raise HTTPException(404, 'User not found.') from exc
    except auth.ProtectedUser as exc:
        raise HTTPException(400, 'The admin token is managed through ADMIN_TOKEN_HASH.') from exc
    except _DB_ERRORS as exc:
        log.exception('Rotating token failed')
        raise HTTPException(503, _DB_DOWN) from exc
    return {'user': user, 'token': token}


@app.delete('/api/admin/users/{user_id}', tags=['admin'])
def disable_user(user_id: uuid.UUID, _: Principal = Depends(require_admin)):
    """Disable a member. Their conversation history is kept."""
    try:
        return {'user': auth.disable_user(user_id)}
    except auth.UserNotFound as exc:
        raise HTTPException(404, 'User not found.') from exc
    except auth.ProtectedUser as exc:
        raise HTTPException(400, 'The admin cannot be disabled.') from exc
    except _DB_ERRORS as exc:
        log.exception('Disabling user failed')
        raise HTTPException(503, _DB_DOWN) from exc
