"""End-to-end ingest test: Confluence page -> HTML -> chunks -> embeddings -> Postgres + Pinecone.

WARNING: this writes to the real Postgres (rag.ingestion_runs, rag.documents, rag.chunks)
and the real Pinecone index (namespace tenant-default), and calls Bedrock.

Usage (from Confluence-RAG):
    python test/ingest_test.py [page_id] [--force]
Default page id: 1048577
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # make `app` and `worker` importable
os.chdir(ROOT)                 # settings read .env from the current directory

from app.db import close_pool, get_connection
from app.vector import index, namespace
from worker.ingest import DEFAULT_TENANT, ingest_page

args = [a for a in sys.argv[1:] if not a.startswith('--')]
PAGE_ID = args[0] if args else '1048577'
FORCE = '--force' in sys.argv


def check(label, ok, detail=''):
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    if not ok:
        sys.exit(1)


print(f'Ingesting Confluence page {PAGE_ID} (force={FORCE})...')
result = ingest_page(PAGE_ID, force=FORCE)
print('Result:', result)
check('ingest finished', result['status'] in ('ingested', 'skipped'), result['status'])

with get_connection() as conn:
    doc = conn.execute('SELECT * FROM rag.documents WHERE confluence_page_id=%s', (PAGE_ID,)).fetchone()
    check('rag.documents row exists', doc is not None)
    check('document status is ingested', doc['status'] == 'ingested', doc['status'])
    chunk_rows = conn.execute('SELECT chunk_id FROM rag.chunks WHERE document_id=%s ORDER BY chunk_index',
                              (doc['document_id'],)).fetchall()
    check('rag.chunks matches chunk_count', len(chunk_rows) == doc['chunk_count'] > 0,
          f"{len(chunk_rows)} rows")
    run = conn.execute('SELECT status FROM rag.ingestion_runs WHERE run_id=%s', (doc['last_run_id'],)).fetchone()
    check('rag.ingestion_runs succeeded', run['status'] == 'succeeded', run['status'])

# Pinecone is eventually consistent, so a just-upserted vector can take a moment to appear.
ids = [r['chunk_id'] for r in chunk_rows]
fetched = index().fetch(ids=ids, namespace=namespace(DEFAULT_TENANT))
check('vectors present in Pinecone', len(fetched.vectors) == len(ids),
      f"{len(fetched.vectors)}/{len(ids)} in {namespace(DEFAULT_TENANT)}")

print('\nTitle :', doc['title'])
print('Author:', doc['author'], '| version:', doc['confluence_version'], '| labels:', doc['labels'])
print('Chunks:', ids)
close_pool()
print('\nAll checks passed.')
