"""Upgrade an existing local knowledge database to the current schema.

The canonical migration logic lives in :func:`app.db.init_db`, which adds
missing columns, recreates an obsolete FTS shape, restores published-row index
coverage, and installs the current triggers. Running this command repeatedly
is safe.

Usage:
    python tools/migrate_schema_v2.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import DB_PATH, get_connection, init_db, validate_fts_index


def run_migration(db_path: Path | None = None) -> None:
    path = db_path or DB_PATH
    init_db(path=path)
    conn = get_connection(path=path)
    try:
        indexed = validate_fts_index(conn)
        conn.commit()
    finally:
        conn.close()
    print(f"Migration complete: {path} ({indexed} published FTS documents)")


if __name__ == "__main__":
    run_migration()
