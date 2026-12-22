"""Apply (or roll back) the authentication migration on rag.users.

Usage (from anywhere):
    python scripts/migrate_auth.py          # apply infra/migrations/001_users_auth.sql
    python scripts/migrate_auth.py --down   # roll back
Safe to run more than once.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

try:
    import psycopg
    from psycopg_pool import PoolTimeout

    from app.db import close_pool, get_connection
except ImportError as exc:
    sys.exit(f"[ERROR] Missing package: {exc}\nRun with the project's Python: conrag\\Scripts\\python.exe scripts\\migrate_auth.py")

MIGRATIONS = ROOT / "infra" / "migrations"
AUTH_COLUMNS = ("role", "token_hash", "is_active", "token_expires_at", "token_rotated_at")


def auth_columns_present(conn) -> list[str]:
    rows = conn.execute("""SELECT column_name FROM information_schema.columns
                           WHERE table_schema='rag' AND table_name='users'""").fetchall()
    have = {r["column_name"] for r in rows}
    return [c for c in AUTH_COLUMNS if c in have]


def main() -> int:
    down = "--down" in sys.argv[1:]
    sql_file = MIGRATIONS / ("001_users_auth_down.sql" if down else "001_users_auth.sql")
    try:
        if not sql_file.is_file():
            raise FileNotFoundError(f"Migration file not found: {sql_file}")
        sql = sql_file.read_text(encoding="utf-8-sig")
        with get_connection() as conn:
            conn.execute(sql)
            present = auth_columns_present(conn)
        if down:
            if present:
                raise RuntimeError(f"Rollback incomplete, columns still present: {', '.join(present)}")
            print("[OK] Rolled back: auth columns removed from rag.users")
        else:
            missing = [c for c in AUTH_COLUMNS if c not in present]
            if missing:
                raise RuntimeError(f"Migration incomplete, columns missing: {', '.join(missing)}")
            print("[OK] rag.users has the auth columns:", ", ".join(AUTH_COLUMNS))
        return 0
    except (PoolTimeout, psycopg.OperationalError) as exc:
        print(f"[ERROR] Could not reach the database: {exc}")
        return 1
    except psycopg.Error as exc:
        print(f"[ERROR] The database rejected the migration: {exc}")
        return 1
    except (OSError, RuntimeError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    finally:
        close_pool()


if __name__ == "__main__":
    sys.exit(main())
