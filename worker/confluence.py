"""Fetch a Confluence page's metadata and download it as HTML.

Required env vars (e.g. in .env):
    CONFLUENCE_BASE_URL   https://<your-domain>.atlassian.net/wiki
    CONFLUENCE_EMAIL      Atlassian account email
    CONFLUENCE_API_TOKEN  API token from id.atlassian.com

Usage:
    python -m worker.confluence <page_id>
"""
import html
import logging
import re
import sys
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

from app.config import settings
log = logging.getLogger('confluence.worker')

PAGES_DIR = Path(__file__).resolve().parent.parent / 'confluencepages'


def _config():
    s = settings()
    missing = [n for n, v in (('CONFLUENCE_BASE_URL', s.confluence_base_url),
                              ('CONFLUENCE_EMAIL', s.confluence_email),
                              ('CONFLUENCE_API_TOKEN', s.confluence_api_token)) if not v]
    if missing:
        raise RuntimeError(f'Missing settings: {", ".join(missing)}')
    return s.confluence_base_url.rstrip('/'), (s.confluence_email, s.confluence_api_token)


def get_page_details(page_id: str) -> dict:
    """Return confluence_page_id, space_key, title, url, confluence_version, author, labels."""
    base, auth = _config()
    with httpx.Client(auth=auth, timeout=30, follow_redirects=True) as client:
        r = client.get(f'{base}/rest/api/content/{page_id}',
                       params={'expand': 'space,version,history,metadata.labels'})
        r.raise_for_status()
        data = r.json()

        label_data = data.get('metadata', {}).get('labels', {})
        labels = [l['name'] for l in label_data.get('results', [])]
        # Labels are paginated (25 by default); fetch the rest if present.
        if label_data.get('_links', {}).get('next'):
            start = len(labels)
            while True:
                lr = client.get(f'{base}/rest/api/content/{page_id}/label',
                                params={'start': start, 'limit': 200})
                lr.raise_for_status()
                results = lr.json().get('results', [])
                if not results:
                    break
                labels.extend(l['name'] for l in results)
                start += len(results)

    links = data.get('_links', {})
    return {
        'confluence_page_id': data['id'],
        'space_key': data['space']['key'],
        'title': data['title'],
        'url': links.get('base', base) + links.get('webui', ''),
        'confluence_version': data['version']['number'],
        # Original creator; use data['version']['by'] for the last editor instead.
        'author': data['history']['createdBy'].get('displayName'),
        'labels': labels,
    }


def list_all_page_ids() -> list[str]:
    """IDs of every current (not trashed/archived) page, across all spaces the API token can see."""
    base, auth = _config()
    ids, start = [], 0
    with httpx.Client(auth=auth, timeout=60, follow_redirects=True) as client:
        while True:
            r = client.get(f'{base}/rest/api/content',
                           params={'type': 'page', 'status': 'current', 'start': start, 'limit': 100})
            r.raise_for_status()
            results = r.json().get('results', [])
            if not results:
                break
            ids.extend(str(p['id']) for p in results)
            start += len(results)
    return ids


def _safe_name(text: str, limit: int = 80) -> str:
    return re.sub(r'[^\w\- ]+', '', text).strip().replace(' ', '_')[:limit]


def download_attachments(page_id: str, dest_dir: Path) -> dict:
    """Download all attachments of the page into dest_dir.

    Returns {original attachment title: local file name}.
    """
    base, auth = _config()
    host = base.rsplit('/wiki', 1)[0]
    saved = {}
    with httpx.Client(auth=auth, timeout=120, follow_redirects=True) as client:
        start = 0
        while True:
            r = client.get(f'{base}/rest/api/content/{page_id}/child/attachment',
                           params={'start': start, 'limit': 100})
            r.raise_for_status()
            results = r.json().get('results', [])
            if not results:
                break
            for att in results:
                # Keep the file name, strip any path characters.
                fname = Path(att['title']).name
                resp = client.get(f"{host}/wiki{att['_links']['download']}")
                resp.raise_for_status()
                dest_dir.mkdir(parents=True, exist_ok=True)
                (dest_dir / fname).write_bytes(resp.content)
                saved[att['title']] = fname
                log.info('Saved attachment %s (%d bytes)', fname, len(resp.content))
            start += len(results)
    return saved


def download_page_html(page_id: str, title: str = '', dest_dir: Path = PAGES_DIR) -> Path:
    """Download the page as an HTML file, plus its images/attachments, into dest_dir.

    Attachments go in a '<page file name>_files' folder next to the HTML, and the
    HTML links to them with relative paths so it opens offline.
    """
    base, auth = _config()
    with httpx.Client(auth=auth, timeout=60, follow_redirects=True) as client:
        r = client.get(f'{base}/rest/api/content/{page_id}',
                       params={'expand': 'body.export_view'})
        r.raise_for_status()
        data = r.json()
    body = data['body']['export_view']['value']
    page_title = title or data['title']

    stem = f'{page_id}_{_safe_name(page_title)}' if _safe_name(page_title) else page_id
    files_dir = dest_dir / f'{stem}_files'
    attachments = download_attachments(page_id, files_dir)

    # Point attachment/thumbnail links at the local copies.
    def relink(m):
        name = unquote(m.group('name'))
        if name in attachments:
            return f'{m.group("attr")}="{quote(files_dir.name)}/{quote(attachments[name])}"'
        return m.group(0)

    body = re.sub(
        r'(?P<attr>src|href)="[^"]*?/download/(?:attachments|thumbnails)/\d+/(?P<name>[^"?/]+)(?:\?[^"]*)?"',
        relink, body)

    doc = (f'<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
           f'<title>{html.escape(page_title)}</title></head>\n'
           f'<body>\n<h1>{html.escape(page_title)}</h1>\n{body}\n</body></html>\n')

    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f'{stem}.html'
    path.write_text(doc, encoding='utf-8')
    log.info('Saved %s (%d bytes, %d attachments)', path, path.stat().st_size, len(attachments))
    return path


def fetch_page(page_id: str) -> dict:
    """Get the page details and save its HTML; details include an 'html_path' key."""
    details = get_page_details(page_id)
    details['html_path'] = str(download_page_html(page_id, details['title']))
    return details


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if len(sys.argv) != 2:
        sys.exit('Usage: python -m worker.confluence <page_id>')
    import json
    print(json.dumps(fetch_page(sys.argv[1]), indent=2))
