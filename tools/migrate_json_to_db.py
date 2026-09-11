"""Load normalized JSON knowledge records into SQLite.

The public repository uses ``data/sample_cases.json``. Private deployments may
provide another file with the same record contract, but raw exports should be
normalized and reviewed before this loader is called.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import DB_PATH, get_connection, init_db

DEFAULT_SOURCE = ROOT / "data" / "sample_cases.json"
BASE_COLUMNS = (
    "id", "title", "problem", "solution", "example", "qv_analog",
    "version_notes", "confidence", "source_type", "source_category",
    "source_url", "ref", "extra",
)
DERIVED_COLUMNS = (
    "context_summary", "tags", "affects_versions", "fixed_in_version", "embedding",
)
ALL_COLUMNS = BASE_COLUMNS + DERIVED_COLUMNS
ALLOWED_INPUT_FIELDS = set(ALL_COLUMNS)
CONFIDENCE_VALUES = {"confirmed", "likely", "unverified", "documentation", "internal_rule"}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TEXT_LIMITS = {
    "title": 200,
    "problem": 8_000,
    "solution": 12_000,
    "example": 8_000,
    "qv_analog": 8_000,
    "version_notes": 4_000,
    "source_url": 2_048,
    "ref": 2_048,
    "context_summary": 4_000,
    "fixed_in_version": 128,
}


def _text(item: dict, field: str, default: str = "") -> str:
    value = item.get(field, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip() if field in {"id", "title", "confidence", "source_type", "source_category"} else value
    if _CONTROL_RE.search(value):
        raise ValueError(f"{field} contains disallowed control characters")
    limit = _TEXT_LIMITS.get(field)
    if limit is not None and len(value) > limit:
        raise ValueError(f"{field} exceeds {limit} characters")
    return value


def _json_object(value, field: str) -> str:
    if value is None:
        value = {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} must contain valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object")
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(encoded) > 16_000 or _CONTROL_RE.search(encoded):
        raise ValueError(f"{field} is too large or contains control characters")
    return encoded


def _json_string_list(value, field: str, *, item_limit: int) -> str:
    if value is None:
        value = []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} must contain a JSON array") from exc
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError(f"{field} must be a JSON array with at most 50 items")
    if any(
        not isinstance(entry, str)
        or not entry.strip()
        or len(entry) > item_limit
        or _CONTROL_RE.search(entry)
        for entry in value
    ):
        raise ValueError(f"{field} must contain bounded non-empty strings")
    return json.dumps(value, ensure_ascii=False)


def normalize_case(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Each knowledge record must be a JSON object")
    unknown = sorted(set(item) - ALLOWED_INPUT_FIELDS)
    if unknown:
        raise ValueError(f"Unknown knowledge-record fields: {', '.join(unknown)}")
    case_id = _text(item, "id")
    title = _text(item, "title")
    if not case_id or not title:
        raise ValueError("Each knowledge record requires non-empty id and title")
    if not _ID_RE.fullmatch(case_id):
        raise ValueError("id must be a bounded public identifier")
    confidence = _text(item, "confidence", "likely")
    if confidence not in CONFIDENCE_VALUES:
        raise ValueError(f"Unsupported confidence value: {confidence}")
    source_type = _text(item, "source_type", "community_case")
    source_category = _text(item, "source_category", "reviewed_source")
    if not _SLUG_RE.fullmatch(source_type) or not _SLUG_RE.fullmatch(source_category):
        raise ValueError("source_type and source_category must be bounded lowercase slugs")
    fixed = item.get("fixed_in_version")
    if fixed is not None and not isinstance(fixed, str):
        raise ValueError("fixed_in_version must be a string or null")
    if fixed is not None:
        fixed = _text(item, "fixed_in_version") or None
    embedding = item.get("embedding")
    if embedding is not None and not isinstance(embedding, (bytes, bytearray, memoryview)):
        raise ValueError("embedding must be binary or null")
    return {
        "id": case_id,
        "title": title,
        "problem": _text(item, "problem"),
        "solution": _text(item, "solution"),
        "example": _text(item, "example"),
        "qv_analog": _text(item, "qv_analog"),
        "version_notes": _text(item, "version_notes"),
        "confidence": confidence,
        "source_type": source_type,
        "source_category": source_category,
        "source_url": _text(item, "source_url"),
        "ref": _text(item, "ref", item.get("source_url") or ""),
        "extra": _json_object(item.get("extra"), "extra"),
        "context_summary": _text(item, "context_summary"),
        "tags": _json_string_list(item.get("tags"), "tags", item_limit=80),
        "affects_versions": _json_string_list(
            item.get("affects_versions"), "affects_versions", item_limit=64
        ),
        "fixed_in_version": fixed,
        "embedding": bytes(embedding) if embedding is not None else None,
    }


def insert_case(conn, item: dict) -> None:
    """Backward-compatible insert: ignore an existing stable ID."""
    row = normalize_case(item)
    placeholders = ",".join("?" for _ in ALL_COLUMNS)
    conn.execute(
        f"INSERT OR IGNORE INTO cases ({','.join(ALL_COLUMNS)}) VALUES ({placeholders})",
        tuple(row[column] for column in ALL_COLUMNS),
    )


def upsert_case(
    conn,
    item: dict,
    *,
    insert_created_at: str | None = None,
) -> str:
    """Synchronize one source-controlled record.

    Returns ``inserted``, ``updated``, or ``unchanged``. Base and derived fields
    participate in change detection; an update replaces the complete normalized
    record and removes stale similarity edges in the caller's transaction. An
    explicit creation timestamp applies only to a new row; ordinary migrations
    retain the schema's runtime timestamp and updates preserve row provenance.
    """
    row = normalize_case(item)
    if insert_created_at is not None and (
        not isinstance(insert_created_at, str)
        or not insert_created_at
        or len(insert_created_at) > 64
        or _CONTROL_RE.search(insert_created_at)
    ):
        raise ValueError("insert_created_at must be a bounded non-empty string")
    current = conn.execute(
        f"SELECT {','.join(ALL_COLUMNS)}, is_published FROM cases WHERE id=?",
        (row["id"],),
    ).fetchone()
    if current is None:
        insert_columns = ALL_COLUMNS
        insert_values = tuple(row[column] for column in ALL_COLUMNS)
        if insert_created_at is not None:
            insert_columns += ("created_at",)
            insert_values += (insert_created_at,)
        placeholders = ",".join("?" for _ in insert_columns)
        conn.execute(
            f"INSERT INTO cases ({','.join(insert_columns)}) VALUES ({placeholders})",
            insert_values,
        )
        return "inserted"

    changed = (
        current["is_published"] != 1
        or any(
            current[column] != row[column]
            for column in ALL_COLUMNS[1:]
        )
    )
    if not changed:
        return "unchanged"

    assignments = ",".join(f"{column}=?" for column in ALL_COLUMNS[1:])
    conn.execute(
        f"UPDATE cases SET {assignments}, is_published=1 WHERE id=?",
        tuple(row[column] for column in ALL_COLUMNS[1:]) + (row["id"],),
    )
    conn.execute(
        "DELETE FROM case_similarities WHERE case_id=? OR related_id=?",
        (row["id"], row["id"]),
    )
    return "updated"


def load_records(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(records, list) or not records:
        raise ValueError(f"No knowledge records found in {path}")
    if any(not isinstance(item, dict) for item in records):
        raise ValueError("Every knowledge record must be a JSON object")
    ids = [str(item.get("id") or "") for item in records]
    duplicates = sorted({value for value in ids if value and ids.count(value) > 1})
    if duplicates:
        raise ValueError(f"Duplicate record IDs: {', '.join(duplicates)}")
    return records


def run_migration(
    source_path: Path = DEFAULT_SOURCE,
    db_path: Path = DB_PATH,
    dry_run: bool = False,
) -> dict[str, int]:
    records = load_records(source_path)
    if dry_run:
        return {"source": len(records), "inserted": 0, "updated": 0, "unchanged": 0}

    init_db(path=db_path)
    conn = get_connection(path=db_path)
    counts = {"source": len(records), "inserted": 0, "updated": 0, "unchanged": 0}
    try:
        conn.execute("BEGIN")
        for item in records:
            status = upsert_case(conn, item)
            counts[status] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = run_migration(args.source, args.db, args.dry_run)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
