"""Create and verify the database schema. Safe to run more than once.

Usage (from anywhere): python scripts/init_db.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # make the `app` package importable
os.chdir(ROOT)  # settings read .env from the current directory

from app.db import close_pool, get_connection  # noqa: E402

SCHEMA_FILE = ROOT / "infra" / "schema.sql"
EXPECTED_TABLES = ("user_inputs",)


def main() -> None:
    try:
        with get_connection() as conn:
            conn.execute(SCHEMA_FILE.read_text(encoding="utf-8"))
            for table in EXPECTED_TABLES:
                row = conn.execute(
                    "SELECT to_regclass(%s) IS NOT NULL AS found", (table,)
                ).fetchone()
                if not row["found"]:
                    raise RuntimeError(f"Table {table!r} was not created")
        print("Schema ready:", ", ".join(EXPECTED_TABLES))
    finally:
        close_pool()


if __name__ == "__main__":
    main()
