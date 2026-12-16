"""PostgreSQL connection pool."""
from contextlib import contextmanager
from functools import lru_cache

from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings


@lru_cache
def get_pool() -> ConnectionPool:
    """Create the pool on first use, so importing this module needs no database."""
    s = settings()
    conninfo = make_conninfo(
        host=s.server_address,
        port=s.port,
        dbname=s.db_name,
        user=s.db_username,
        password=s.password,
        sslmode="require",  # encrypt traffic to RDS
        connect_timeout=10,
    )
    return ConnectionPool(
        conninfo,
        min_size=1,
        max_size=5,
        timeout=15,
        kwargs={"row_factory": dict_row},
        check=ConnectionPool.check_connection,  # replace dropped connections
        open=True,
    )


@contextmanager
def get_connection():
    """Yield a pooled connection; commits on success, rolls back on error."""
    with get_pool().connection() as conn:
        yield conn


def close_pool() -> None:
    """Close the pool, for example when the app shuts down."""
    if get_pool.cache_info().currsize:
        get_pool().close()
        get_pool.cache_clear()
