"""Authentication and authorization: bearer tokens stored as SHA-256 hashes in rag.users.

Roles: one `admin` (bootstrapped from ADMIN_TOKEN_HASH) and any number of `member`s created by the admin.
Everyone shares the `workspace` document group; the role only controls which actions are allowed.
See docs/AUTH_ADMIN_AND_MEMBERS.md.
"""
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass

import psycopg
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import PoolTimeout

from app.config import settings
from app.db import get_connection

log = logging.getLogger(__name__)

ADMIN_EXTERNAL_ID = 'admin'
DEV_DISPLAY_NAME = 'Admin (auth disabled, dev only)'
TOKEN_PREFIX = 'rag_'
WORKSPACE_GROUPS = ('workspace',)
_HASH_RE = re.compile(r'^[0-9a-f]{64}$')
EXTERNAL_ID_RE = r'^[A-Za-z0-9._@-]{1,64}$'


class UserExists(Exception):
    """external_id or email is already taken."""


class UserNotFound(Exception):
    pass


class ProtectedUser(Exception):
    """The admin cannot be disabled or have its token rotated through the API."""


@dataclass(frozen=True)
class Principal:
    """Who is calling. Built from the database row, never from the request body."""
    user_id: uuid.UUID
    subject: str
    role: str
    display_name: str = ''
    tenant: str = 'default'  # worker.ingest.DEFAULT_TENANT
    groups: tuple = WORKSPACE_GROUPS

    @property
    def is_admin(self) -> bool:
        return self.role == 'admin'


# ---------------------------------------------------------------- tokens
def generate_token() -> str:
    """A new random bearer token (shown once, only its hash is stored)."""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------- startup
def validate_startup_config() -> None:
    """Refuse to start with an unsafe or incomplete auth configuration."""
    s = settings()
    if not s.auth_enabled:
        if s.app_env.lower() != 'dev':
            raise RuntimeError("AUTH_ENABLED=false is only allowed when APP_ENV=dev")
        log.warning('Authentication is DISABLED (APP_ENV=dev). Every request runs as the admin.')
        return
    if not s.admin_token_hash:
        raise RuntimeError('ADMIN_TOKEN_HASH is required when authentication is enabled '
                           '(generate with: python scripts/generate_admin_token.py)')
    if not _HASH_RE.match(s.admin_token_hash.strip().lower()):
        raise RuntimeError('ADMIN_TOKEN_HASH must be a 64-character lowercase hex SHA-256 digest')


_bootstrap_lock = threading.Lock()
_bootstrapped = False


def bootstrap_admin() -> None:
    """Upsert the single admin row from ADMIN_TOKEN_HASH. Idempotent; retried lazily if the DB was down."""
    global _bootstrapped
    s = settings()
    with _bootstrap_lock:
        if _bootstrapped:
            return
        with get_connection() as conn:
            if s.auth_enabled:
                conn.execute(
                    """INSERT INTO rag.users(external_id, display_name, role, token_hash, is_active, token_rotated_at)
                       VALUES (%s, 'Administrator', 'admin', %s, true, now())
                       ON CONFLICT (external_id) DO UPDATE
                       SET role='admin', is_active=true, token_expires_at=NULL,
                           token_rotated_at = CASE WHEN rag.users.token_hash IS DISTINCT FROM EXCLUDED.token_hash
                                                   THEN now() ELSE rag.users.token_rotated_at END,
                           token_hash=EXCLUDED.token_hash""",
                    (ADMIN_EXTERNAL_ID, s.admin_token_hash.strip().lower()))
            else:  # dev only: an admin row without a token
                conn.execute(
                    """INSERT INTO rag.users(external_id, display_name, role) VALUES (%s, %s, 'admin')
                       ON CONFLICT (external_id) DO UPDATE SET role='admin', is_active=true""",
                    (ADMIN_EXTERNAL_ID, DEV_DISPLAY_NAME))
        _bootstrapped = True


# ---------------------------------------------------------------- failed-attempt limiter
_fail_lock = threading.Lock()
_failures: dict[str, deque] = defaultdict(deque)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else 'unknown'


def _too_many_failures(key: str) -> bool:
    limit, now = settings().auth_fail_limit_per_minute, time.monotonic()
    with _fail_lock:
        q = _failures[key]
        while q and now - q[0] > 60:
            q.popleft()
        if not q:
            _failures.pop(key, None)
        return len(q) >= limit


def _record_failure(key: str) -> None:
    with _fail_lock:
        _failures[key].append(time.monotonic())


def reset_rate_limit() -> None:
    """For tests."""
    with _fail_lock:
        _failures.clear()


# ---------------------------------------------------------------- dependencies
def _unauthorized() -> HTTPException:
    return HTTPException(401, 'Authentication required or token invalid.', headers={'WWW-Authenticate': 'Bearer'})


def _principal_from_row(row) -> Principal:
    return Principal(user_id=row['user_id'], subject=row['external_id'] or str(row['user_id']),
                     role=row['role'], display_name=row['display_name'] or '')


def _tenant() -> str:
    from worker.ingest import DEFAULT_TENANT  # local import: keeps this module light
    return DEFAULT_TENANT


# Declares the bearer scheme so Swagger (/api/docs) shows an Authorize button. auto_error=False: the checks
# below produce our own 401/429 responses, so this only feeds the OpenAPI document.
bearer_scheme = HTTPBearer(auto_error=False, description='Paste your access token (starts with rag_).')


def current_principal(request: Request,
                      _credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> Principal:
    """FastAPI dependency: verify the bearer token and return the caller. 401 / 429 / 503 on failure."""
    s = settings()
    try:
        if not _bootstrapped:
            bootstrap_admin()
        if not s.auth_enabled:  # dev only (validate_startup_config guarantees APP_ENV=dev)
            with get_connection() as conn:
                row = conn.execute("""SELECT user_id, external_id, display_name, role FROM rag.users
                                      WHERE external_id=%s""", (ADMIN_EXTERNAL_ID,)).fetchone()
            return _with_tenant(_principal_from_row(row))

        key = _client_key(request)
        if _too_many_failures(key):
            raise HTTPException(429, 'Too many failed attempts. Try again later.', headers={'Retry-After': '60'})
        header = request.headers.get('authorization', '')
        scheme, _, token = header.partition(' ')
        token = token.strip()
        if scheme.lower() != 'bearer' or not token:
            _record_failure(key)
            raise _unauthorized()

        digest = hash_token(token)
        with get_connection() as conn:
            row = conn.execute(
                """SELECT user_id, external_id, display_name, role, token_hash FROM rag.users
                   WHERE token_hash=%s AND is_active AND (token_expires_at IS NULL OR token_expires_at > now())""",
                (digest,)).fetchone()
            if row is None or not hmac.compare_digest(row['token_hash'], digest):
                _record_failure(key)
                raise _unauthorized()
            conn.execute("""UPDATE rag.users SET last_seen_at=now() WHERE user_id=%s
                            AND (last_seen_at IS NULL OR last_seen_at < now() - make_interval(secs => %s))""",
                         (row['user_id'], s.token_last_used_interval_seconds))
        return _with_tenant(_principal_from_row(row))
    except HTTPException:
        raise
    except (psycopg.Error, PoolTimeout) as exc:
        log.exception('Database unavailable during authentication')
        raise HTTPException(503, 'Service temporarily unavailable. Try again shortly.') from exc


def _with_tenant(p: Principal) -> Principal:
    return Principal(p.user_id, p.subject, p.role, p.display_name, tenant=_tenant(), groups=p.groups)


def require_role(*roles: str):
    """Dependency factory: 403 unless the caller has one of the roles."""
    def dep(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(403, 'You do not have permission to do this.')
        return principal
    return dep


require_admin = require_role('admin')


# ---------------------------------------------------------------- user management (admin API)
_USER_COLS = """user_id, external_id, display_name, email, role, is_active, created_at, last_seen_at,
                token_expires_at, token_rotated_at"""


def create_member(external_id: str, display_name: str, email: str | None = None,
                  expires_in_days: int | None = None) -> tuple[dict, str]:
    """Create a member and return (user row, plain token). The token is not recoverable later."""
    token = generate_token()
    try:
        with get_connection() as conn:
            row = conn.execute(
                f"""INSERT INTO rag.users(external_id, display_name, email, role, token_hash, token_expires_at, token_rotated_at)
                    VALUES (%s, %s, %s, 'member', %s,
                            CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(days => %s::int) END, now())
                    RETURNING {_USER_COLS}""",
                (external_id, display_name, email or None, hash_token(token), expires_in_days, expires_in_days)).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        raise UserExists() from exc
    return row, token


def list_users() -> list[dict]:
    with get_connection() as conn:
        return conn.execute(f"SELECT {_USER_COLS} FROM rag.users ORDER BY role, created_at").fetchall()


def rotate_token(user_id: uuid.UUID, expires_in_days: int | None = None) -> tuple[dict, str]:
    """Issue a new token for a member; the old one stops working immediately."""
    token = generate_token()
    with get_connection() as conn:
        found = conn.execute('SELECT role FROM rag.users WHERE user_id=%s', (user_id,)).fetchone()
        if not found:
            raise UserNotFound()
        if found['role'] == 'admin':
            raise ProtectedUser()
        row = conn.execute(
            f"""UPDATE rag.users SET token_hash=%s, is_active=true, token_rotated_at=now(),
                    token_expires_at = CASE WHEN %s::int IS NULL THEN NULL ELSE now() + make_interval(days => %s::int) END
                WHERE user_id=%s RETURNING {_USER_COLS}""",
            (hash_token(token), expires_in_days, expires_in_days, user_id)).fetchone()
    return row, token


def disable_user(user_id: uuid.UUID) -> dict:
    """Disable a member (history is kept). The admin cannot be disabled."""
    with get_connection() as conn:
        found = conn.execute('SELECT role FROM rag.users WHERE user_id=%s', (user_id,)).fetchone()
        if not found:
            raise UserNotFound()
        if found['role'] == 'admin':
            raise ProtectedUser()
        return conn.execute(f'UPDATE rag.users SET is_active=false WHERE user_id=%s RETURNING {_USER_COLS}',
                            (user_id,)).fetchone()
