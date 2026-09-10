"""Build a deterministic SQLite demo database from synthetic fixtures."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import get_connection, init_db, validate_fts_index
from app.public_contract import (
    PUBLIC_CONFIDENCE_LEVELS,
    PUBLIC_SOURCE_TYPES,
    public_synthetic_record_error,
)
from tools.migrate_json_to_db import upsert_case

DEFAULT_SOURCE = ROOT / "data" / "sample_cases.json"
DEFAULT_OUTPUT = ROOT / "demo_kb.db"
PUBLIC_DEMO_CREATED_AT = "2000-01-01 00:00:00"
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def load_sample_cases(path: Path = DEFAULT_SOURCE) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("synthetic") is not True:
        raise ValueError("Public demo input must declare synthetic=true")
    rows = payload.get("cases")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Public demo input has no cases")
    ids = [row.get("id") for row in rows]
    if any(not value for value in ids) or len(ids) != len(set(ids)):
        raise ValueError("Every sample case must have a unique, non-empty id")
    for row in rows:
        error = public_synthetic_record_error(row)
        if error:
            raise ValueError(error)
    return rows


def _checkpoint_or_fail(conn: sqlite3.Connection) -> None:
    """Materialize every validated WAL frame before publishing the base file."""
    result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if result is None or int(result[0]) != 0:
        raise RuntimeError("Database WAL checkpoint was busy; output was not replaced")


def _validate_built_database(
    conn: sqlite3.Connection,
    expected_rows: int,
) -> tuple[int, int]:
    canonical = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    published = conn.execute(
        "SELECT COUNT(*) FROM cases WHERE is_published=1"
    ).fetchone()[0]
    indexed = validate_fts_index(conn, require_all_content=True)
    if canonical != expected_rows or published != canonical or indexed != canonical:
        raise RuntimeError(
            "Database validation failed: "
            f"source={expected_rows}, cases={canonical}, "
            f"published={published}, fts={indexed}"
        )
    return canonical, indexed


def _database_family(path: Path) -> tuple[Path, ...]:
    return (
        path,
        *(Path(str(path) + suffix) for suffix in _SQLITE_SIDECAR_SUFFIXES),
    )


def _remove_temporary_family(path: Path) -> None:
    for candidate in _database_family(path):
        candidate.unlink(missing_ok=True)


def _refuse_destination_sidecars(path: Path) -> None:
    """Refuse to publish across state owned by an existing SQLite connection.

    A WAL can contain committed pages that SQLite would replay over a newly
    replaced base file. Deleting it would instead discard uncheckpointed state,
    so the only safe unattended action is to leave the complete destination
    family untouched and require the operator to stop/checkpoint its users.
    """
    existing = [
        candidate.name
        for candidate in _database_family(path)[1:]
        if candidate.exists()
    ]
    if existing:
        raise RuntimeError(
            "Destination SQLite sidecar exists; stop all readers/writers and "
            "checkpoint or recover the existing database before rebuilding: "
            + ", ".join(existing)
        )


def build_database(source: Path = DEFAULT_SOURCE, output: Path = DEFAULT_OUTPUT) -> dict:
    rows = load_sample_cases(source)
    output = output.resolve()
    _refuse_destination_sidecars(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{output.name}.",
        suffix=".building",
        dir=output.parent,
    )
    os.close(descriptor)
    temp = Path(temp_name)
    try:
        init_db(path=temp)
        conn = get_connection(path=temp)
        try:
            conn.execute("BEGIN")
            for row in rows:
                upsert_case(conn, row)
            conn.execute(
                "UPDATE cases SET created_at=?",
                (PUBLIC_DEMO_CREATED_AT,),
            )
            conn.commit()
            canonical, indexed = _validate_built_database(conn, len(rows))
            conn.commit()
            _checkpoint_or_fail(conn)
        finally:
            conn.close()

        # Reopen and validate the exact base artifact that will be renamed.
        # A second successful checkpoint ensures validation itself left no WAL
        # frames outside that artifact.
        conn = get_connection(path=temp)
        try:
            canonical, indexed = _validate_built_database(conn, len(rows))
            conn.commit()
            _checkpoint_or_fail(conn)
        finally:
            conn.close()

        wal = Path(str(temp) + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise RuntimeError("Database WAL still contains data; output was not replaced")
        for sidecar in _database_family(temp)[1:]:
            sidecar.unlink(missing_ok=True)

        # Recheck immediately before publication. This narrows, but cannot
        # eliminate, a cross-process race; callers must keep the destination
        # closed for the duration of a rebuild.
        _refuse_destination_sidecars(output)
        os.replace(temp, output)
    finally:
        _remove_temporary_family(temp)
    return {"source": len(rows), "cases": canonical, "fts": indexed, "output": str(output)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    result = build_database(args.source, args.output)
    print(
        "Built synthetic demo DB: "
        f"{result['cases']} records, {result['fts']} FTS rows -> {result['output']}"
    )


if __name__ == "__main__":
    main()
