"""Ingest a Confluence page: fetch HTML -> clean text -> chunk -> embed -> Pinecone + Postgres.

Usage (from Confluence-RAG):
    python -m worker.ingest <page_id> [--force]
"""
import hashlib
import json
import logging
import re
import sys
from html.parser import HTMLParser

from app.models import embed_batch, embedding_model_name
from app.config import settings
from app.db import get_connection
from app.observability import trace
from app.storage import delete_prefix, get_text, page_prefix
from app.vector import delete_document, upsert
from worker.confluence import fetch_page, get_page_details

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('confluence.worker')

DEFAULT_TENANT = 'default'
CHUNK_SIZE, CHUNK_OVERLAP = 1200, 180   # max chars per chunk / overlap used only when one section is split
_HEADING_TAGS = {'h1': 1, 'h2': 2, 'h3': 3, 'h4': 4, 'h5': 5, 'h6': 6}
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


class _SectionExtractor(HTMLParser):
    """Walks the page and groups text under the heading hierarchy (h1..h6).

    Produces sections: {'path': [h1, h2, ...], 'level': int, 'text': str}. Paragraph breaks are kept as '\\n'.
    """
    def __init__(self, title: str):
        super().__init__()
        self.title = title
        self.stack = []            # [(level, heading text)]
        self.sections = []
        self._buf, self._skip, self._h = [], 0, None   # _h = [level, parts] while inside a heading tag
        self._cur = {'path': [], 'level': 0}

    def _flush(self):
        text = re.sub(r'[ \t]+', ' ', ''.join(self._buf))
        text = '\n'.join(l.strip() for l in text.split('\n') if l.strip())
        if text: self.sections.append({**self._cur, 'text': text})
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS: self._skip += 1
        elif tag in _HEADING_TAGS:
            self._flush()
            self._h = [_HEADING_TAGS[tag], []]
        elif tag in _BLOCK_TAGS: self._buf.append('\n')
        elif tag == 'img':
            alt = dict(attrs).get('alt')
            if alt: self._buf.append(f' [image: {alt}] ')

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS: self._skip = max(0, self._skip - 1)
        elif tag in _HEADING_TAGS and self._h:
            level, parts = self._h
            self._h = None
            name = ' '.join(''.join(parts).split())
            if name:
                while self.stack and self.stack[-1][0] >= level: self.stack.pop()
                self.stack.append((level, name))
                self._cur = {'path': [n for _, n in self.stack], 'level': level}
        elif tag in _BLOCK_TAGS: self._buf.append('\n')

    def handle_data(self, data):
        if self._skip: return
        (self._h[1] if self._h else self._buf).append(data)

    def result(self):
        self._flush()
        for sec in self.sections:                     # text before the first heading belongs to the page itself
            if not sec['path']: sec['path'] = [self.title]
        return self.sections


def html_to_sections(html_text: str, title: str = '') -> list:
    parser = _SectionExtractor(title)
    parser.feed(html_text)
    return parser.result()


def _split_text(text, size, overlap):
    """Split one oversized section on paragraph, then sentence, then word boundaries."""
    units = []
    for para in text.split('\n'):
        if len(para) <= size: units.append(para)
        else: units += [x for x in re.split(r'(?<=[.!?])\s+', para) if x]
    out, cur = [], ''
    for u in units:
        while len(u) > size:                           # single sentence longer than a chunk: cut at a space
            cut = u.rfind(' ', 0, size) or size
            if cut <= 0: cut = size
            if cur: out.append(cur); cur = ''
            out.append(u[:cut]); u = u[cut:].lstrip()
        if cur and len(cur) + 1 + len(u) > size:
            out.append(cur); cur = ''
        cur = f'{cur}\n{u}' if cur else u
    if cur: out.append(cur)
    if overlap:                                        # prepend the tail of the previous chunk, on a word boundary
        for i in range(len(out) - 1, 0, -1):
            tail = out[i - 1][-overlap:]
            if ' ' in tail and out[i - 1][-overlap - 1:-overlap].strip(): tail = tail.split(' ', 1)[1]
            out[i] = f'{tail.strip()}\n{out[i]}'
    return out


def section_chunks(sections, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """One chunk per section; sections longer than `size` are split. Sections never share a chunk."""
    for sec in sections:
        path = sec['path']
        meta = {'heading_path': ' > '.join(path), 'heading_level': sec['level'],
                'section': path[0], 'subsection': path[1] if len(path) > 1 else '',
                'section_depth': len(path)}
        pieces = [sec['text']] if len(sec['text']) <= size else _split_text(sec['text'], size, overlap)
        for n, piece in enumerate(pieces):
            yield {**meta, 'part': n + 1, 'parts': len(pieces), 'text': piece}


def part_meta(part):
    return {k: v for k, v in part.items() if k != 'text'}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


@trace("ingest_html_file")
def ingest_html_file(s3_uri: str, details: dict, tenant: str = DEFAULT_TENANT, force: bool = False,
                     trigger: str = 'manual') -> dict:
    """Chunk, embed and store one Confluence HTML page that has been uploaded to S3.

    `s3_uri` points at the page.html object. `details` is the dict from worker.confluence
    (page id, space_key, title, url, confluence_version, author, labels).
    """
    if trigger not in ('manual', 'scheduled', 'reindex'):
        raise ValueError(f'Unknown ingestion trigger: {trigger}')
    s = settings()
    page_id = details['confluence_page_id']
    html_text = get_text(s3_uri)
    text = html_to_text(html_text)
    if not text: raise ValueError(f'No extractable text in {s3_uri}')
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
               VALUES (%s, %s, %s, %s::jsonb, %s, %s, 1) RETURNING run_id''',
            (trigger, embedding_model_name(), s.bedrock_embedding_model_dimension,
             json.dumps({'strategy': 'section', 'size': CHUNK_SIZE, 'overlap': CHUNK_OVERLAP}),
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
            (page_id, details['space_key'], details['title'], details['url'], s3_uri,
             details['confluence_version'], details['author'], details['labels'],
             content_hash, len(text), run_id)).fetchone()['document_id']

    try:
        parts = list(section_chunks(html_to_sections(html_text, details['title'])))
        if not parts: raise ValueError(f'No extractable text in {s3_uri}')
        base_meta = {'document_id': str(doc_id), 'confluence_page_id': page_id,
                     'space_key': details['space_key'], 'title': details['title'],
                     'url': details['url'], 'author': details['author'] or '',
                     'labels': details['labels'], 'confluence_version': details['confluence_version'],
                     # Same ACL fields vector.search() filters on; Confluence has no per-page ACL here.
                     'owner_sub': '', 'allowed_groups': ['workspace']}
        vectors, rows = [], []
        # Embed with the heading path in front so the vector carries the section context.
        # One batched call is much faster than one call per chunk with the local model.
        embeddings = embed_batch([f"{details['title']} > {p['heading_path']}\n\n{p['text']}" for p in parts])
        for i, (part, values) in enumerate(zip(parts, embeddings)):
            chunk_id = f'{page_id}#{i:04d}'
            body = part['text']
            vectors.append({'id': chunk_id, 'values': values,
                            'metadata': {**base_meta, 'chunk_index': i, 'text': body, **part_meta(part)}})
            rows.append((chunk_id, doc_id, i, part['heading_path'], body, _sha256(body),
                         embedding_model_name(), namespace, run_id))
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
                    '''INSERT INTO rag.chunks(chunk_id, document_id, chunk_index, heading_path, content, content_hash,
                           embedding_model, pinecone_namespace, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)''', rows)
            conn.execute("UPDATE rag.documents SET status='ingested', chunk_count=%s, ingested_at=now() "
                         "WHERE document_id=%s", (len(parts), doc_id))
            conn.execute("UPDATE rag.ingestion_runs SET status='succeeded', docs_changed=1, chunks_upserted=%s, "
                         "chunks_deleted=%s, finished_at=now() WHERE run_id=%s", (len(parts), len(stale), run_id))
        log.info('Ingested page %s (%s) chunks=%d', page_id, details['title'], len(parts))
        return {'confluence_page_id': page_id, 'status': 'ingested', 'chunks': len(parts)}
    except Exception as exc:
        log.exception('Ingestion failed for page %s', page_id)
        # Don't leave half-ingested vectors searchable (old chunks plus any new ones already upserted).
        try:
            _purge_chunks(tenant, doc_id, extra_ids=[v['id'] for v in locals().get('vectors', [])])
        except Exception:
            log.exception('Could not purge vectors for failed page %s', page_id)
        with get_connection() as conn:
            conn.execute("UPDATE rag.documents SET status='failed', last_error=%s WHERE document_id=%s",
                         (str(exc)[:1000], doc_id))
            conn.execute("UPDATE rag.ingestion_runs SET status='failed', errors=%s::jsonb, finished_at=now() "
                         "WHERE run_id=%s", (json.dumps([{'page_id': page_id, 'error': str(exc)[:500]}]), run_id))
        raise


def _purge_chunks(tenant: str, doc_id, extra_ids=()) -> int:
    """Delete a document's vectors from Pinecone and its rows from rag.chunks."""
    with get_connection() as conn:
        ids = {r['chunk_id'] for r in conn.execute(
            'SELECT chunk_id FROM rag.chunks WHERE document_id=%s', (doc_id,)).fetchall()}
        ids.update(extra_ids)
        for i in range(0, len(ids), 100):
            delete_document(tenant, list(ids)[i:i + 100])
        conn.execute('DELETE FROM rag.chunks WHERE document_id=%s', (doc_id,))
    return len(ids)


def delete_page(page_id: str, tenant: str = DEFAULT_TENANT) -> dict:
    """Mark a page deleted and remove its vectors so it can no longer be retrieved."""
    with get_connection() as conn:
        row = conn.execute('SELECT document_id FROM rag.documents WHERE confluence_page_id=%s',
                           (page_id,)).fetchone()
    if not row:
        return {'confluence_page_id': page_id, 'status': 'not_found', 'chunks_deleted': 0}
    removed = _purge_chunks(tenant, row['document_id'])
    delete_prefix(page_prefix(tenant, page_id))        # all stored versions of the page and its attachments
    with get_connection() as conn:
        conn.execute("UPDATE rag.documents SET status='deleted', chunk_count=0 WHERE document_id=%s",
                     (row['document_id'],))
    return {'confluence_page_id': page_id, 'status': 'deleted', 'chunks_deleted': removed}


def ingest_page(page_id: str, tenant: str = DEFAULT_TENANT, force: bool = False,
                trigger: str = 'manual') -> dict:
    """Upload the Confluence page (HTML + attachments) to S3, then ingest it from there.

    If this exact Confluence version is already ingested, nothing is downloaded or uploaded.
    """
    details = get_page_details(page_id)
    if not force:
        with get_connection() as conn:
            row = conn.execute('SELECT status, confluence_version FROM rag.documents '
                               'WHERE confluence_page_id=%s', (details['confluence_page_id'],)).fetchone()
        if row and row['status'] == 'ingested' and row['confluence_version'] == details['confluence_version']:
            log.info('Page %s version %s already ingested, skipping download and upload',
                     page_id, row['confluence_version'])
            return {'confluence_page_id': details['confluence_page_id'], 'status': 'skipped', 'chunks': 0}
    details = fetch_page(page_id, tenant=tenant, details=details)
    return ingest_html_file(details['s3_uri'], details, tenant=tenant, force=force, trigger=trigger)


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    if len(args) != 1:
        sys.exit('Usage: python -m worker.ingest <page_id> [--force]')
    print(json.dumps(ingest_page(args[0], force='--force' in sys.argv), indent=2))
