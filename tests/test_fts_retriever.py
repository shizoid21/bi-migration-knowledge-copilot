from __future__ import annotations
import json
import pytest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _populate(conn, cases):
    from tools.migrate_json_to_db import insert_case
    for c in cases:
        row = {
            "id": c["id"], "title": c["title"],
            "problem": c["problem"], "solution": c["solution"],
            "example": c.get("example", ""),
            "qv_analog": c.get("qv_analog", ""),
            "version_notes": c.get("version_notes", ""),
            "confidence": c.get("confidence", "likely"),
            "source_type": c.get("source_type", "telegram"),
            "source_category": "public_telegram_community",
            "source_url": "",
            "ref": "sample://test-fixture",
            "extra": c.get("extra", "{}"),
        }
        insert_case(conn, row)
    conn.commit()


def test_search_returns_hits(in_memory_db, sample_cases):
    _populate(in_memory_db, sample_cases)
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(conn=in_memory_db)
    hits = r.search("AGGR")
    assert len(hits) >= 1
    assert hits[0]["id"] == "PIX-TG-0001"


def test_search_empty_query_returns_empty(in_memory_db, sample_cases):
    _populate(in_memory_db, sample_cases)
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(conn=in_memory_db)
    hits = r.search("")
    assert hits == []


def test_hit_has_required_fields(in_memory_db, sample_cases):
    _populate(in_memory_db, sample_cases)
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(conn=in_memory_db)
    hits = r.search("Set Analysis")
    assert len(hits) >= 1
    h = hits[0]
    for field in ("id", "title", "confidence", "score", "match_reason",
                  "source_type", "source_category", "ref", "_item"):
        assert field in h, f"Нет поля {field} в хите"
    assert "_title_stems" in h["_item"]
    assert "extra" in h["_item"]


def test_max_hits_respected(in_memory_db, sample_cases):
    _populate(in_memory_db, sample_cases)
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(conn=in_memory_db)
    hits = r.search("PIX", max_hits=1)
    assert len(hits) <= 1
