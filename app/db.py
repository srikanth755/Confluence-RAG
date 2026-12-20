"""PostgreSQL connection pool."""
import time
from contextlib import contextmanager
from functools import lru_cache
import json

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from app.config import settings

REQUIRED_SETTINGS = ("rds_server_address", "rds_db_name", "rds_db_username", "rds_db_password")
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5
CONNECT_TIMEOUT_SECONDS = 15


def check_settings() -> None:
    """Fail early, naming any database setting that is empty."""
    s = settings()
    missing = [key.upper() for key in REQUIRED_SETTINGS if not getattr(s, key)]
    if missing:
        raise ValueError(f"Missing in .env: {', '.join(missing)}")


def _open_pool(conninfo: str) -> ConnectionPool:
    """Open a pool and wait until it has a working connection."""
    pool = ConnectionPool(
        conninfo,
        min_size=1,
        max_size=5,
        timeout=CONNECT_TIMEOUT_SECONDS,
        kwargs={"row_factory": dict_row},
        check=ConnectionPool.check_connection,  # replace dropped connections
        open=True,
    )
    try:
        pool.wait(timeout=CONNECT_TIMEOUT_SECONDS)
    except PoolTimeout:
        pool.close()
        raise
    return pool


@lru_cache
def get_pool() -> ConnectionPool:
    """Create the pool on first use, retrying if the database is unreachable."""
    check_settings()
    s = settings()
    conninfo = make_conninfo(
        host=s.rds_server_address,
        port=s.rds_port,
        dbname=s.rds_db_name,
        user=s.rds_db_username,
        password=s.rds_db_password,
        sslmode="require",  # encrypt traffic to RDS
        connect_timeout=10,
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(
            f"Connecting to {s.rds_db_name} at {s.rds_server_address} "
            f"(attempt {attempt} of {MAX_ATTEMPTS})..."
        )
        try:
            pool = _open_pool(conninfo)
        except PoolTimeout as exc:
            if attempt == MAX_ATTEMPTS:
                print("[ERROR] Could not reach the database")
                raise
            print(f"[WARN] {exc}. Retrying in {RETRY_DELAY_SECONDS}s...")
            time.sleep(RETRY_DELAY_SECONDS)
        else:
            print("[OK] Connected to the database")
            return pool



@contextmanager
def get_connection():
    """Yield a pooled connection; commits on success, rolls back on error."""
    try:
        with get_pool().connection() as conn:
            yield conn
    except (PoolTimeout, psycopg.Error) as exc:
        print(f"[ERROR] Database operation failed: {exc}")
        raise  # the caller decides how to respond

def audit(conn, actor, tenant, action, detail):
    conn.execute('INSERT INTO audit_events (actor,tenant_id,action,detail) VALUES (%s,%s,%s,%s)',
                 (actor, tenant, action, json.dumps(detail)))


def close_pool() -> None:
    """Close the pool, for example when the app shuts down."""
    if get_pool.cache_info().currsize:
        get_pool().close()
        get_pool.cache_clear()
        print("[OK] Database pool closed")
