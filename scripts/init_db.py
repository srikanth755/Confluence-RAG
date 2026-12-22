"""Create and verify the database schema. Safe to run more than once.

Usage (from anywhere): python scripts/init_db.py
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # make the `app` package importable
os.chdir(ROOT)  # settings read .env from the current directory

try:
    import psycopg
    from psycopg_pool import PoolTimeout

    from app.db import close_pool, get_connection
except ImportError as exc:
    sys.exit(
        f"[ERROR] Missing package: {exc}\n"
        r"Run with the project's Python: conrag\Scripts\python.exe scripts\init_db.py"
    )

SCHEMA_FILE = ROOT / "infra" / "schema.sql"
SCHEMA = "rag"
EXPECTED_TABLES = (
    "ingestion_runs", "documents", "chunks", "users", "conversations", "messages",
    "user_memories", "query_traces", "retrieved_chunks", "feedback",
)


def read_schema() -> str:
    """Return the schema SQL, rejecting a missing or empty file."""
    if not SCHEMA_FILE.is_file():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_FILE}")
    sql = SCHEMA_FILE.read_text(encoding="utf-8-sig")  # tolerate a Windows BOM
    if not sql.strip():
        raise ValueError(f"Schema file is empty: {SCHEMA_FILE}")
    print(f"[OK] Schema file read: {SCHEMA_FILE.name}")
    return sql


def missing_tables(conn) -> list[str]:
    """Return the expected tables that do not exist yet."""
    return [t for t in EXPECTED_TABLES
            if not conn.execute("SELECT to_regclass(%s) IS NOT NULL AS found",
                                (f"{SCHEMA}.{t}",)).fetchone()["found"]]


def apply_schema(sql: str) -> None:
    """Apply the schema once, then verify. schema.sql is not re-runnable (plain CREATE TYPE/TABLE),
    so an already-complete database is left untouched."""
    with get_connection() as conn:
        missing = missing_tables(conn)
        if not missing:
            print("[OK] Schema already present, nothing to apply")
        elif len(missing) < len(EXPECTED_TABLES):
            raise RuntimeError(f"Schema is partly applied (missing: {', '.join(missing)}). "
                               "Fix or drop the rag schema manually before re-running.")
        else:
            conn.execute(sql)
            print("[OK] Schema applied")
        missing = missing_tables(conn)
        if missing:
            raise RuntimeError(f"Tables were not created: {', '.join(missing)}")
        have = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name='users'",
            (SCHEMA,)).fetchall()}
        no_auth = [c for c in ("role", "token_hash", "is_active", "token_expires_at") if c not in have]
        if no_auth:
            print(f"[WARN] rag.users lacks auth columns ({', '.join(no_auth)}). "
                  "Run: python scripts/migrate_auth.py")
        for table in EXPECTED_TABLES:
            print(f"[OK] Table verified: {SCHEMA}.{table}")


def main() -> int:
    """Return 0 on success, 1 on failure."""
    print("Initialising the database...")
    try:
        apply_schema(read_schema())
    except (PoolTimeout, psycopg.OperationalError) as exc:
        print(f"[ERROR] Could not reach the database: {exc}")
        print("Check SERVER_ADDRESS, PORT, DB_NAME, DB_USERNAME and PASSWORD in .env,")
        print("and that the RDS security group allows your IP address.")
        return 1
    except psycopg.Error as exc:
        print(f"[ERROR] The database rejected the schema: {exc}")
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    finally:
        close_pool()

    print("Schema ready:", ", ".join(EXPECTED_TABLES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
