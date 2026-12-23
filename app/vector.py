from app.observability import trace
import logging
import time
from functools import lru_cache
from pinecone import Pinecone, ServerlessSpec
from app.config import settings


log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def index():
    """Return an initialized Pinecone index. Safe for repeated requests in one process."""
    s = settings()
    if not s.pinecone_api_key:
        raise RuntimeError("PINECONE_API_KEY is missing from .env")
    if not s.pinecone_index_name:
        raise RuntimeError("PINECONE_INDEX_NAME is missing from .env")
    pc = Pinecone(api_key=s.pinecone_api_key)
    name = s.pinecone_index_name
    # Describe rather than list: avoids listing every index and works for existing indexes.
    try:
        info = pc.describe_index(name)
    except Exception as exc:
        # Only create on an actual 404; never hide auth/network failures.
        if getattr(exc, 'status', None) != 404:
            raise
        log.info('Creating Pinecone index %s (dimension=%d, metric=cosine)', name, s.bge_embedding_model_dimension)
        try:
            pc.create_index(name=name, dimension=s.bge_embedding_model_dimension, metric='cosine',
                spec=ServerlessSpec(cloud=s.pinecone_cloud, region=s.pinecone_region))
        except Exception as create_exc:
            # Another process may have created the index concurrently.
            if getattr(create_exc, 'status', None) != 409:
                raise
        info = pc.describe_index(name)
    if int(info.dimension) != s.bge_embedding_model_dimension:
        raise ValueError(f'Pinecone index {name} dimension={info.dimension}, expected {s.bge_embedding_model_dimension}. '
                         'Use a different index name or matching BGE_EMBEDDING_MODEL_DIMENSION.')
    if str(info.metric).lower() != 'cosine':
        raise ValueError(f'Pinecone index {name} must use cosine metric, got {info.metric}')
    deadline = time.monotonic() + s.pinecone_ready_timeout
    while not pc.describe_index(name).status['ready']:
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Pinecone index {name} was not ready within {s.pinecone_ready_timeout}s')
        time.sleep(3)
    log.info('Pinecone index %s ready', name)
    return pc.Index(name)

def namespace(tenant):
    return 'tenant-' + tenant


def _client():
    s = settings()
    if not s.pinecone_api_key:
        raise RuntimeError("PINECONE_API_KEY is missing from .env")
    return Pinecone(api_key=s.pinecone_api_key)


def list_namespaces():
    """Return namespace names in the configured index, with their vector counts."""
    stats = index().describe_index_stats()
    return [{'namespace': name, 'vector_count': ns.vector_count}
            for name, ns in sorted((stats.namespaces or {}).items())]


def list_indexes():
    """Return the indexes available in the project the API key belongs to."""
    return [{'name': i.name, 'dimension': i.dimension, 'metric': i.metric,
             'host': i.host, 'ready': bool(i.status['ready'])}
            for i in _client().list_indexes()]


def list_projects():
    """Return Pinecone projects.

    A normal API key is scoped to a single project and cannot list others. Listing
    projects needs the Admin API, so set PINECONE_CLIENT_ID / PINECONE_CLIENT_SECRET
    (service account credentials). Without them, only the current project is
    reachable, so an empty list is returned.
    """
    s = settings()
    client_id = getattr(s, 'pinecone_client_id', None)
    client_secret = getattr(s, 'pinecone_client_secret', None)
    if not (client_id and client_secret):
        log.warning('Pinecone admin credentials not configured; cannot list projects')
        return []
    from pinecone import Admin
    admin = Admin(client_id=client_id, client_secret=client_secret)
    return [{'id': p.id, 'name': p.name} for p in admin.project.list()]

@trace("upsert")
def upsert(tenant, records):
    return index().upsert(vectors=records, namespace=namespace(tenant))

@trace("search")
def search(tenant, vector, groups, owner, limit=5):
    acl = {'$or': [{'allowed_groups': {'$in': list(groups)}},
                   {'owner_sub': {'$eq': owner}}]}
    # Over-fetch: some matches may be dropped below if their document isn't 'ingested'.
    result = index().query(vector=vector, top_k=limit * 3, include_metadata=True,
                           namespace=namespace(tenant), filter=acl)
    hits = [{'id': m.id, 'score': m.score, 'metadata': m.metadata or {}} for m in result.matches]
    return _only_ingested(hits)[:limit]


def _only_ingested(hits):
    """Keep only hits whose document is status='ingested' in Postgres (drops pending/failed/deleted)."""
    from app.db import get_connection
    doc_ids = list({h['metadata'].get('document_id') for h in hits if h['metadata'].get('document_id')})
    if not doc_ids:
        return []
    with get_connection() as conn:
        rows = conn.execute("SELECT document_id::text AS document_id FROM rag.documents "
                            "WHERE status = 'ingested' AND document_id::text = ANY(%s)", (doc_ids,)).fetchall()
    ok = {r['document_id'] for r in rows}
    return [h for h in hits if h['metadata'].get('document_id') in ok]

def accessible_chunk_ids(tenant, chunk_ids, groups, owner):
    """Return the subset of chunk_ids the caller may read, using the same ACL fields search() filters on.

    Used by tools that read Postgres directly (get_page, find_documents), where Pinecone's query filter
    is not applied. Fails closed: if the ACL cannot be read, no id is returned as accessible because the
    exception propagates to the caller. It is deliberately not turned into an empty set, which callers
    would report as "not found" and so hide a Pinecone outage.
    """
    chunk_ids = list(dict.fromkeys(chunk_ids))
    allowed, groups = set(), set(groups)
    try:
        for i in range(0, len(chunk_ids), 100):
            res = index().fetch(ids=chunk_ids[i:i + 100], namespace=namespace(tenant))
            for cid, vec in (getattr(res, 'vectors', None) or {}).items():
                meta = getattr(vec, 'metadata', None) or {}
                if groups & set(meta.get('allowed_groups') or []) or (owner and meta.get('owner_sub') == owner):
                    allowed.add(cid)
    except Exception:
        log.exception('ACL fetch failed; no access granted')
        raise
    return allowed


def delete_document(tenant, ids):
    if ids:
        index().delete(ids=ids, namespace=namespace(tenant))
