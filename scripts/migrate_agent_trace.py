"""Apply (or roll back) the agent-trace migration on rag.query_traces.

Usage (from anywhere):
    python scripts/migrate_agent_trace.py          # apply infra/migrations/002_agent_trace.sql
    python scripts/migrate_agent_trace.py --down   # roll back (drops stored agent traces)
Safe to run more than once. Until it is applied the app still works; it just cannot store agent traces.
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
    sys.exit(f"[ERROR] Missing package: {exc}\nRun with the project's Python: conrag\\Scripts\\python.exe scripts\\migrate_agent_trace.py")

MIGRATIONS = ROOT / "infra" / "migrations"


def column_present(conn) -> bool:
    row = conn.execute("""SELECT 1 AS ok FROM information_schema.columns
                          WHERE table_schema='rag' AND table_name='query_traces' AND column_name='agent_trace'""").fetchone()
    return bool(row)


def main() -> int:
    down = "--down" in sys.argv[1:]
    sql_file = MIGRATIONS / ("002_agent_trace_down.sql" if down else "002_agent_trace.sql")
    try:
        if not sql_file.is_file():
            raise FileNotFoundError(f"Migration file not found: {sql_file}")
        with get_connection() as conn:
            conn.execute(sql_file.read_text(encoding="utf-8-sig"))
            present = column_present(conn)
        if down and present:
            raise RuntimeError("Rollback incomplete: rag.query_traces.agent_trace still exists")
        if not down and not present:
            raise RuntimeError("Migration incomplete: rag.query_traces.agent_trace is missing")
        print("[OK] Rolled back: agent_trace removed" if down else "[OK] rag.query_traces has the agent_trace column")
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
