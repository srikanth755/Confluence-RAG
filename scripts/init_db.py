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
EXPECTED_TABLES = ("user_inputs",)


def read_schema() -> str:
    """Return the schema SQL, rejecting a missing or empty file."""
    if not SCHEMA_FILE.is_file():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_FILE}")
    sql = SCHEMA_FILE.read_text(encoding="utf-8-sig")  # tolerate a Windows BOM
    if not sql.strip():
        raise ValueError(f"Schema file is empty: {SCHEMA_FILE}")
    print(f"[OK] Schema file read: {SCHEMA_FILE.name}")
    return sql


def apply_schema(sql: str) -> None:
    """Apply and verify the schema in one transaction."""
    with get_connection() as conn:
        conn.execute(sql)
        for table in EXPECTED_TABLES:
            row = conn.execute(
                "SELECT to_regclass(%s) IS NOT NULL AS found", (table,)
            ).fetchone()
            if not row["found"]:
                raise RuntimeError(f"Table {table!r} was not created")
            print(f"[OK] Table verified: {table}")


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
