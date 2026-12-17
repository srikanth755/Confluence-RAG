"""Ingest a Confluence page: fetch HTML -> clean text -> chunk -> embed -> Pinecone + Postgres.

Usage (from Confluence-RAG):
    python -m worker.ingest <page_id> [--force]
"""
import hashlib
import json
import logging
import sys
from html.parser import HTMLParser
from pathlib import Path

from app.aws import embed
from app.config import settings
from app.db import get_connection
from app.observability import trace
from app.vector import delete_document, upsert
from worker.confluence import fetch_page

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('confluence.worker')

DEFAULT_TENANT = 'default'
CHUNK_SIZE, CHUNK_OVERLAP = 1200, 180
_BLOCK_TAGS = {'p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
               'table', 'ul', 'ol', 'pre', 'blockquote'}
_SKIP_TAGS = {'script', 'style', 'head'}


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS: self._skip += 1
        elif tag in _BLOCK_TAGS: self.parts.append('\n')
        elif tag == 'img':
            alt = dict(attrs).get('alt')
            if alt: self.parts.append(f' [image: {alt}] ')

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS: self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS: self.parts.append('\n')

    def handle_data(self, data):
        if not self._skip: self.parts.append(data)


def html_to_text(html_text: str) -> str:
    parser = _TextExtractor()
    parser.feed(html_text)
    return ' '.join(''.join(parser.parts).split())


def chunks(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    text = ' '.join(text.split())
    pos = 0
    while pos < len(text):
        yield text[pos:pos + size]
        if pos + size >= len(text): break
        pos += size - overlap


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


@trace("ingest_html_file")
def ingest_html_file(html_path, details: dict, tenant: str = DEFAULT_TENANT, force: bool = False) -> dict:
    """Chunk, embed and store one downloaded Confluence HTML page.

    `details` is the dict from worker.confluence (page id, space_key, title, url,
    confluence_version, author, labels).
    """
    s = settings()
    page_id = details['confluence_page_id']
    text = html_to_text(Path(html_path).read_text(encoding='utf-8'))
    if not text: raise ValueError(f'No extractable text in {html_path}')
    content_hash = _sha256(text)

    with get_connection() as conn:
        existing = conn.execute('SELECT document_id, content_hash, status FROM rag.documents '
                                'WHERE confluence_page_id=%s', (page_id,)).fetchone()
        if existing and existing['status'] == 'ingested' and existing['content_hash'] == content_hash and not force:
            log.info('Page %s unchanged, skipping', page_id)
            return {'confluence_page_id': page_id, 'status': 'skipped', 'chunks': 0}
        namespace = 'tenant-' + tenant
        run_id = conn.execute(
            '''INSERT INTO rag.ingestion_runs(trigger, embedding_model, embedding_dim, chunking_config,
                   pinecone_index, pinecone_namespace, docs_seen)
               VALUES ('manual', %s, %s, %s::jsonb, %s, %s, 1) RETURNING run_id''',
            (s.bedrock_embedding_model, s.bedrock_embedding_model_dimension,
             json.dumps({'strategy': 'fixed', 'size': CHUNK_SIZE, 'overlap': CHUNK_OVERLAP}),
             s.pinecone_index_name, namespace)).fetchone()['run_id']
        doc_id = conn.execute(
            '''INSERT INTO rag.documents(confluence_page_id, space_key, title, url, source_file,
                   confluence_version, author, labels, content_hash, char_count, status, last_run_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)
               ON CONFLICT (confluence_page_id) DO UPDATE SET
                   space_key=EXCLUDED.space_key, title=EXCLUDED.title, url=EXCLUDED.url,
                   source_file=EXCLUDED.source_file, confluence_version=EXCLUDED.confluence_version,
                   author=EXCLUDED.author, labels=EXCLUDED.labels, content_hash=EXCLUDED.content_hash,
                   char_count=EXCLUDED.char_count, status='pending', last_error=NULL,
                   last_run_id=EXCLUDED.last_run_id
               RETURNING document_id''',
            (page_id, details['space_key'], details['title'], details['url'], Path(html_path).name,
             details['confluence_version'], details['author'], details['labels'],
             content_hash, len(text), run_id)).fetchone()['document_id']

    try:
        parts = list(chunks(text))
        base_meta = {'document_id': str(doc_id), 'confluence_page_id': page_id,
                     'space_key': details['space_key'], 'title': details['title'],
                     'url': details['url'], 'author': details['author'] or '',
                     'labels': details['labels'], 'confluence_version': details['confluence_version'],
                     # Same ACL fields vector.search() filters on; Confluence has no per-page ACL here.
                     'owner_sub': '', 'allowed_groups': ['workspace']}
        vectors, rows = [], []
        for i, part in enumerate(parts):
            chunk_id = f'{page_id}#{i:04d}'
            vectors.append({'id': chunk_id, 'values': embed(part),
                            'metadata': {**base_meta, 'chunk_index': i, 'text': part}})
            rows.append((chunk_id, doc_id, i, part, _sha256(part), s.bedrock_embedding_model, namespace, run_id))
        # Keep batches small; Pinecone metadata must fit the index's limits.
        for i in range(0, len(vectors), 50): upsert(tenant, vectors[i:i + 50])

        with get_connection() as conn:
            old = [r['chunk_id'] for r in conn.execute(
                'SELECT chunk_id FROM rag.chunks WHERE document_id=%s', (doc_id,)).fetchall()]
            stale = [c for c in old if c not in {v['id'] for v in vectors}]
            delete_document(tenant, stale)
            conn.execute('DELETE FROM rag.chunks WHERE document_id=%s', (doc_id,))
            with conn.cursor() as cur:
                cur.executemany(
                    '''INSERT INTO rag.chunks(chunk_id, document_id, chunk_index, content, content_hash,
                           embedding_model, pinecone_namespace, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''', rows)
            conn.execute("UPDATE rag.documents SET status='ingested', chunk_count=%s, ingested_at=now() "
                         "WHERE document_id=%s", (len(parts), doc_id))
            conn.execute("UPDATE rag.ingestion_runs SET status='succeeded', docs_changed=1, chunks_upserted=%s, "
                         "chunks_deleted=%s, finished_at=now() WHERE run_id=%s", (len(parts), len(stale), run_id))
        log.info('Ingested page %s (%s) chunks=%d', page_id, details['title'], len(parts))
        return {'confluence_page_id': page_id, 'status': 'ingested', 'chunks': len(parts)}
    except Exception as exc:
        log.exception('Ingestion failed for page %s', page_id)
        with get_connection() as conn:
            conn.execute("UPDATE rag.documents SET status='failed', last_error=%s WHERE document_id=%s",
                         (str(exc)[:1000], doc_id))
            conn.execute("UPDATE rag.ingestion_runs SET status='failed', errors=%s::jsonb, finished_at=now() "
                         "WHERE run_id=%s", (json.dumps([{'page_id': page_id, 'error': str(exc)[:500]}]), run_id))
        raise


def ingest_page(page_id: str, tenant: str = DEFAULT_TENANT, force: bool = False) -> dict:
    """Download the Confluence page (HTML + attachments) and ingest it."""
    details = fetch_page(page_id)
    return ingest_html_file(details['html_path'], details, tenant=tenant, force=force)


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    if len(args) != 1:
        sys.exit('Usage: python -m worker.ingest <page_id> [--force]')
    print(json.dumps(ingest_page(args[0], force='--force' in sys.argv), indent=2))
