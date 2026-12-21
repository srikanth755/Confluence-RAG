"""S3 storage for downloaded Confluence pages (HTML + attachments), under versioned prefixes.

Key layout:
    confluence/<tenant>/<page_id>/v<version>/page.html
    confluence/<tenant>/<page_id>/v<version>/attachments/<file>
"""
import mimetypes
from pathlib import Path

from app.aws import client
from app.config import settings


def _bucket() -> str:
    name = settings().aws_s3_bucket_name
    if not name:
        raise RuntimeError('Missing setting: AWS_S3_BUCKET_NAME')
    return name


def page_prefix(tenant: str, page_id: str, version=None) -> str:
    base = f'confluence/{tenant}/{page_id}/'
    return base if version is None else f'{base}v{version}/'


def s3_uri(key: str) -> str:
    return f's3://{_bucket()}/{key}'


def _parse_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith('s3://'):
        raise ValueError(f'Not an S3 URI: {uri}')
    bucket, _, key = uri[5:].partition('/')
    return bucket, key


def upload_dir(local_dir, prefix: str) -> list[str]:
    """Upload every file under local_dir to <prefix><relative path>. Returns the keys."""
    s3, bucket, keys = client('s3'), _bucket(), []
    root = Path(local_dir)
    for path in sorted(p for p in root.rglob('*') if p.is_file()):
        key = prefix + path.relative_to(root).as_posix()
        extra = {}
        ctype = mimetypes.guess_type(path.name)[0]
        if ctype: extra['ContentType'] = ctype
        if path.suffix.lower() == '.html': extra['ContentType'] = 'text/html; charset=utf-8'
        s3.upload_file(str(path), bucket, key, ExtraArgs=extra or None)
        keys.append(key)
    return keys


def get_text(uri: str) -> str:
    bucket, key = _parse_uri(uri)
    return client('s3').get_object(Bucket=bucket, Key=key)['Body'].read().decode('utf-8')


def delete_prefix(prefix: str) -> int:
    """Delete every object under prefix (all versions of a page). Returns the number removed."""
    s3, bucket, removed = client('s3'), _bucket(), 0
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=prefix):
        objs = [{'Key': o['Key']} for o in page.get('Contents', [])]
        if objs:
            s3.delete_objects(Bucket=bucket, Delete={'Objects': objs, 'Quiet': True})
            removed += len(objs)
    return removed
