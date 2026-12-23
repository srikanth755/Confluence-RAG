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
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

from app.config import settings
from app.storage import page_prefix, s3_uri, upload_dir
log = logging.getLogger('confluence.worker')


def _config():
    s = settings()
    missing = [n for n, v in (('CONFLUENCE_BASE_URL', s.confluence_base_url),
                              ('CONFLUENCE_EMAIL', s.confluence_email),
                              ('CONFLUENCE_API_TOKEN', s.confluence_api_token)) if not v]
    if missing:
        raise RuntimeError(f'Missing settings: {", ".join(missing)}')
    return s.confluence_base_url.rstrip('/'), (s.confluence_email, s.confluence_api_token)


def _host(base: str) -> str:
    return base.rsplit('/wiki', 1)[0]


def _paginate(client: httpx.Client, base: str, path: str, params: dict | None = None):
    """Yield every result of a v2 list endpoint, following cursor-based `_links.next`."""
    url, params = f'{base}/api/v2{path}', dict(params or {})
    while url:
        r = client.get(url, params=params)
        r.raise_for_status()
        body = r.json()
        yield from body.get('results', [])
        nxt = body.get('_links', {}).get('next')
        # `next` is a full path (/wiki/api/v2/...?cursor=...) that already carries the query.
        url, params = (_host(base) + nxt if nxt else None), None


def get_page_details(page_id: str) -> dict:
    """Return confluence_page_id, space_key, title, url, confluence_version, author, labels."""
    base, auth = _config()
    with httpx.Client(auth=auth, timeout=30, follow_redirects=True) as client:
        r = client.get(f'{base}/api/v2/pages/{page_id}')
        r.raise_for_status()
        data = r.json()

        sr = client.get(f'{base}/api/v2/spaces/{data["spaceId"]}')
        sr.raise_for_status()
        space_key = sr.json()['key']

        labels = [l['name'] for l in _paginate(client, base, f'/pages/{page_id}/labels', {'limit': 250})]

        # v2 only gives the creator's accountId; resolve the display name (best effort).
        author = None
        account_id = data.get('authorId')
        if account_id:
            try:
                ur = client.get(f'{base}/rest/api/user', params={'accountId': account_id})
                if ur.is_success:
                    author = ur.json().get('displayName')
            except httpx.HTTPError:
                log.warning('Could not resolve author for page %s', page_id)

    links = data.get('_links', {})
    return {
        'confluence_page_id': str(data['id']),
        'space_key': space_key,
        'title': data['title'],
        'url': links.get('base', base) + links.get('webui', ''),
        'confluence_version': data['version']['number'],
        # Original creator (authorId); use data['version']['authorId'] for the last editor instead.
        'author': author,
        'labels': labels,
    }


def list_all_page_ids() -> list[str]:
    """IDs of every current (not trashed/archived) page, across all spaces the API token can see."""
    base, auth = _config()
    with httpx.Client(auth=auth, timeout=60, follow_redirects=True) as client:
        return [str(p['id']) for p in _paginate(client, base, '/pages',
                                                {'status': 'current', 'limit': 250})]


def _safe_name(text: str, limit: int = 80) -> str:
    return re.sub(r'[^\w\- ]+', '', text).strip().replace(' ', '_')[:limit]


def download_attachments(page_id: str, dest_dir: Path) -> dict:
    """Download all attachments of the page into dest_dir.

    Returns {original attachment title: local file name}.
    """
    base, auth = _config()
    host = _host(base)
    saved = {}
    with httpx.Client(auth=auth, timeout=120, follow_redirects=True) as client:
        for att in _paginate(client, base, f'/pages/{page_id}/attachments', {'limit': 250}):
            # Keep the file name, strip any path characters.
            fname = Path(att['title']).name
            link = att.get('downloadLink') or att['_links']['download']
            if not link.startswith('/wiki'):
                link = '/wiki' + link
            resp = client.get(host + link)
            resp.raise_for_status()
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / fname).write_bytes(resp.content)
            saved[att['title']] = fname
            log.info('Saved attachment %s (%d bytes)', fname, len(resp.content))
    return saved


def download_page_html(page_id: str, dest_dir: Path, title: str = '') -> Path:
    """Download the page as dest_dir/page.html, plus its images/attachments in dest_dir/attachments/.

    The HTML links to attachments with relative paths, so the layout stays valid once uploaded to S3.
    """
    base, auth = _config()
    with httpx.Client(auth=auth, timeout=60, follow_redirects=True) as client:
        r = client.get(f'{base}/api/v2/pages/{page_id}', params={'body-format': 'view'})
        r.raise_for_status()
        data = r.json()
    body = data['body']['view']['value']
    page_title = title or data['title']

    files_dir = dest_dir / 'attachments'
    attachments = download_attachments(page_id, files_dir)

    # Point attachment/thumbnail links at the copies stored next to the page.
    def relink(m):
        name = unquote(m.group('name'))
        if name in attachments:
            return f'{m.group("attr")}="{files_dir.name}/{quote(attachments[name])}"'
        return m.group(0)

    body = re.sub(
        r'(?P<attr>src|href)="[^"]*?/download/(?:attachments|thumbnails)/\d+/(?P<name>[^"?/]+)(?:\?[^"]*)?"',
        relink, body)

    doc = (f'<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
           f'<title>{html.escape(page_title)}</title></head>\n'
           f'<body>\n<h1>{html.escape(page_title)}</h1>\n{body}\n</body></html>\n')

    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / 'page.html'
    path.write_text(doc, encoding='utf-8')
    log.info('Downloaded %s (%d bytes, %d attachments)', page_id, path.stat().st_size, len(attachments))
    return path


def fetch_page(page_id: str, tenant: str = 'default', details: dict | None = None) -> dict:
    """Download the page (HTML + attachments) to a temp dir, upload it to S3 under a versioned
    prefix, and return the details plus 's3_uri' (the page.html object) and 's3_prefix'.

    Nothing is kept on local disk. Pass `details` if already fetched, to avoid a second API call.
    """
    details = details or get_page_details(page_id)
    prefix = page_prefix(tenant, details['confluence_page_id'], details['confluence_version'])
    with tempfile.TemporaryDirectory(prefix='confluence_') as tmp:
        download_page_html(page_id, Path(tmp), details['title'])
        keys = upload_dir(tmp, prefix)
    log.info('Uploaded %d files to s3 prefix %s', len(keys), prefix)
    details['s3_prefix'] = prefix
    details['s3_uri'] = s3_uri(prefix + 'page.html')
    return details


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if len(sys.argv) != 2:
        sys.exit('Usage: python -m worker.confluence <page_id>')
    import json
    print(json.dumps(fetch_page(sys.argv[1]), indent=2))
