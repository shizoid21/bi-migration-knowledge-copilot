from __future__ import annotations
import json
import sqlite3
from pathlib import Path
import pytest


def test_migrate_inserts_cases(tmp_path, sample_cases):
    """Функция вставки кейсов корректно записывает в cases + cases_fts."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.db import init_db, get_connection
    from tools.migrate_json_to_db import insert_case

    db_path = tmp_path / "test.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)

    for c in sample_cases:
        insert_case(conn, c)
    conn.commit()

    rows = conn.execute("SELECT id, title FROM cases").fetchall()
    assert len(rows) == 2
    assert rows[0]["id"] == "PIX-TG-0001"

    # FTS работает
    fts_rows = conn.execute(
        "SELECT id FROM cases_fts WHERE cases_fts MATCH 'AGGR'"
    ).fetchall()
    assert len(fts_rows) >= 1
    conn.close()


def test_migrate_skips_duplicate(tmp_path, sample_cases):
    from app.db import init_db, get_connection
    from tools.migrate_json_to_db import insert_case

    db_path = tmp_path / "test.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)

    insert_case(conn, sample_cases[0])
    insert_case(conn, sample_cases[0])  # дубль — должен пропустить
    conn.commit()

    count = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    assert count == 1
    conn.close()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"confidence": "certain"}, "Unsupported confidence"),
        ({"solution": {"nested": "not text"}}, "solution must be a string"),
        ({"tags": ["ok", 42]}, "tags must contain bounded"),
        ({"unexpected": "value"}, "Unknown knowledge-record fields"),
        ({"id": "not an id with spaces"}, "bounded public identifier"),
    ],
)
def test_normalize_case_rejects_malformed_contract(sample_cases, change, message):
    from tools.migrate_json_to_db import normalize_case

    with pytest.raises(ValueError, match=message):
        normalize_case({**sample_cases[0], **change})


def test_normalize_case_canonicalizes_json_fields(sample_cases):
    from tools.migrate_json_to_db import normalize_case

    row = normalize_case({
        **sample_cases[0],
        "extra": {"synthetic": True},
        "tags": ["grain", "join"],
        "affects_versions": ["1.34"],
    })

    assert json.loads(row["extra"]) == {"synthetic": True}
    assert json.loads(row["tags"]) == ["grain", "join"]
    assert json.loads(row["affects_versions"]) == ["1.34"]
