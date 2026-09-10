"""Regression tests for auditable case retirement and resurrection."""
from __future__ import annotations

from app.db import retire_case
from app.retrieval.fts_retriever import FtsRetriever
from tools.migrate_json_to_db import insert_case, upsert_case


def test_retired_case_leaves_audit_row_but_disappears_from_retrieval(
    in_memory_db, sample_cases
):
    first, second = sample_cases
    insert_case(in_memory_db, first)
    insert_case(in_memory_db, second)
    in_memory_db.execute(
        "INSERT INTO case_similarities(case_id, related_id, score) VALUES (?, ?, ?)",
        (first["id"], second["id"], 0.9),
    )
    in_memory_db.commit()
    retriever = FtsRetriever(conn=in_memory_db)

    assert [hit["id"] for hit in retriever.search("AGGR", max_hits=8)]
    assert retire_case(in_memory_db, first["id"]) is True
    in_memory_db.commit()

    row = in_memory_db.execute(
        "SELECT is_published FROM cases WHERE id=?", (first["id"],)
    ).fetchone()
    assert row["is_published"] == 0
    assert first["id"] not in {
        hit["id"] for hit in retriever.search("AGGR", max_hits=8)
    }
    assert in_memory_db.execute(
        "SELECT COUNT(*) FROM case_similarities "
        "WHERE case_id=? OR related_id=?",
        (first["id"], first["id"]),
    ).fetchone()[0] == 0


def test_upsert_republishes_a_retired_case(in_memory_db, sample_cases):
    case = sample_cases[0]
    insert_case(in_memory_db, case)
    in_memory_db.commit()
    assert retire_case(in_memory_db, case["id"]) is True
    in_memory_db.commit()

    assert upsert_case(in_memory_db, case) == "updated"
    in_memory_db.commit()

    assert in_memory_db.execute(
        "SELECT is_published FROM cases WHERE id=?", (case["id"],)
    ).fetchone()[0] == 1
    assert case["id"] in {
        hit["id"] for hit in FtsRetriever(conn=in_memory_db).search("AGGR")
    }


def test_retiring_unknown_or_already_retired_case_is_idempotent(
    in_memory_db, sample_cases
):
    case = sample_cases[0]
    insert_case(in_memory_db, case)
    assert retire_case(in_memory_db, case["id"]) is True
    assert retire_case(in_memory_db, case["id"]) is False
    assert retire_case(in_memory_db, "missing") is False
    assert retire_case(in_memory_db, None) is False
