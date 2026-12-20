"""Re-sync every page we know about with Confluence (run on a schedule).

First, every current page in every space the API token can see that is not yet in
rag.documents is ingested as new. Then, for each row in rag.documents:
  - page exists in Confluence      -> ingest_page(trigger='scheduled'); unchanged pages are skipped
  - page returns 404 (deleted)     -> delete_page(): remove vectors, mark status='deleted'
  - page is 'deleted' but exists   -> re-ingested (a restored page comes back)
  - anything else (401/403/5xx...) -> counted as a failure; nothing is deleted

Usage (from Confluence-RAG):
    python -m worker.sync
Exit code is 1 if any page failed.
"""
import json
import logging
import sys

import httpx

from app.db import get_connection
from worker.confluence import get_page_details, list_all_page_ids
from worker.ingest import DEFAULT_TENANT, delete_page, ingest_page

log = logging.getLogger('confluence.worker')


def sync_all(tenant: str = DEFAULT_TENANT) -> dict:
    with get_connection() as conn:
        rows = conn.execute('SELECT confluence_page_id, status::text AS status '
                            'FROM rag.documents ORDER BY created_at').fetchall()

    summary = {'total': len(rows), 'discovered_new': 0, 'ingested': 0, 'skipped': 0, 'deleted': 0,
               'restored': 0, 'still_deleted': 0, 'failed': 0, 'errors': []}

    # Discover pages in every space we can see. If listing fails, still sync the known pages.
    known = {r['confluence_page_id'] for r in rows}
    new_ids = []
    try:
        new_ids = [p for p in dict.fromkeys(list_all_page_ids()) if p not in known]
    except Exception as exc:
        log.exception('Could not list Confluence pages; syncing known pages only')
        summary['failed'] += 1
        summary['errors'].append({'page_id': '*discovery*', 'error': str(exc)[:300]})
    summary['total'] += len(new_ids)

    for page_id in new_ids:
        try:
            ingest_page(page_id, tenant=tenant, trigger='scheduled')
            summary['discovered_new'] += 1
        except Exception as exc:
            log.exception('Sync failed for new page %s', page_id)
            summary['failed'] += 1
            summary['errors'].append({'page_id': page_id, 'error': str(exc)[:300]})

    for row in rows:
        page_id, was_deleted = row['confluence_page_id'], row['status'] == 'deleted'
        try:
            # Existence check first, so a 404 from an attachment download is never mistaken
            # for a deleted page.
            try:
                get_page_details(page_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                if was_deleted:
                    summary['still_deleted'] += 1
                else:
                    delete_page(page_id, tenant=tenant)
                    summary['deleted'] += 1
                    log.info('Page %s no longer exists in Confluence; removed', page_id)
                continue

            result = ingest_page(page_id, tenant=tenant, trigger='scheduled')
            if result['status'] == 'skipped':
                summary['skipped'] += 1
            else:
                summary['restored' if was_deleted else 'ingested'] += 1
        except Exception as exc:
            log.exception('Sync failed for page %s', page_id)
            summary['failed'] += 1
            summary['errors'].append({'page_id': page_id, 'error': str(exc)[:300]})
    return summary


if __name__ == '__main__':
    result = sync_all()
    print(json.dumps(result, indent=2))
    sys.exit(1 if result['failed'] else 0)
