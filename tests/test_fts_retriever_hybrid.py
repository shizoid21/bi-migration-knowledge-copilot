import json
import struct
import pytest
import numpy as np
from pathlib import Path


@pytest.fixture
def hybrid_db(tmp_path):
    from app.db import init_db, get_connection
    from tools.migrate_schema_v2 import run_migration
    db_path = tmp_path / "kb.db"
    init_db(path=db_path)
    run_migration(db_path=db_path)
    conn = get_connection(path=db_path)

    def _vec(seed: float) -> bytes:
        v = np.full(768, seed, dtype=np.float32)
        v /= np.linalg.norm(v)
        return v.tobytes()

    cases = [
        ("PIX-TG-0001", "Кеш виджета", "виджет не обновляется", "очистить кеш", "v1.33", '["виджет","кеш"]', '["1.33"]', None, _vec(0.1)),
        ("PIX-TG-0002", "Авторизация сбоит", "пользователь не входит", "сбросить пароль", "", '["авторизация"]', '["1.34"]', None, _vec(0.2)),
        ("PIX-TG-0003", "Дашборд не грузит", "дашборд пустой", "перезагрузить браузер", "", '["дашборд"]', '["1.33","1.34"]', None, _vec(0.9)),
    ]
    for cid, title, problem, solution, version_notes, tags, affects_versions, fixed_in, emb in cases:
        conn.execute(
            "INSERT INTO cases (id, title, problem, solution, version_notes, tags, affects_versions, fixed_in_version, embedding, context_summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, title, problem, solution, version_notes, tags, affects_versions, fixed_in, emb, f"context for {cid}"),
        )
    conn.execute("INSERT INTO case_similarities (case_id, related_id, score) VALUES (?, ?, ?)", ("PIX-TG-0001", "PIX-TG-0003", 0.9))
    conn.commit()
    conn.close()
    return db_path


def test_version_filter_includes_matching(hybrid_db):
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(db_path=hybrid_db)
    hits = r.search("виджет авторизация дашборд", max_hits=10, version="1.33")
    ids = {h["id"] for h in hits}
    assert "PIX-TG-0001" in ids  # affects_versions contains "1.33"
    assert "PIX-TG-0003" in ids  # affects_versions contains "1.33"


def test_version_filter_excludes_non_matching(hybrid_db):
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(db_path=hybrid_db)
    hits = r.search("авторизация", max_hits=10, version="1.33")
    ids = {h["id"] for h in hits}
    assert "PIX-TG-0002" not in ids  # affects_versions = ["1.34"] only


def test_context_summary_in_hit(hybrid_db):
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(db_path=hybrid_db)
    hits = r.search("виджет", max_hits=5)
    hit = next((h for h in hits if h["id"] == "PIX-TG-0001"), None)
    assert hit is not None
    assert hit.get("context_summary") == "context for PIX-TG-0001"


def test_related_in_hit(hybrid_db):
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(db_path=hybrid_db)
    hits = r.search("виджет", max_hits=5)
    hit = next((h for h in hits if h["id"] == "PIX-TG-0001"), None)
    assert hit is not None
    assert "PIX-TG-0003" in hit.get("related", [])


def test_rrf_merge_orders_by_combined_rank():
    from app.retrieval.fts_retriever import _rrf_merge
    # B is rank 1 in BM25 and rank 0 in cosine → combined score strictly > A (rank 0 BM25, rank 1 cosine)
    # because they are symmetric, we break tie by giving B a unique edge: A is rank 0 BM25 / rank 2 cosine
    bm25 = [{"id": "A", "score": 10.0}, {"id": "B", "score": 5.0}, {"id": "C", "score": 1.0}]
    cosine = [("B", 0.95), ("C", 0.8), ("A", 0.5)]
    result = _rrf_merge(bm25, cosine, k=60)
    # A: rank0 BM25 (1/61) + rank2 cosine (1/63) = 0.03226
    # B: rank1 BM25 (1/62) + rank0 cosine (1/61) = 0.03252  → B strictly wins
    assert result[0] == "B"


def test_exact_version_matching_does_not_use_substrings():
    from app.retrieval.fts_retriever import _same_version

    assert _same_version("v1.3", "1.3.0")
    assert not _same_version("1.3", "11.33")
    assert not _same_version("demo-1.0", "demo-1.01")


def test_hybrid_hit_exposes_the_rrf_score_used_for_ordering(hybrid_db, monkeypatch):
    from app.retrieval.fts_retriever import FtsRetriever

    monkeypatch.setattr("app.retrieval.embedder.embed", lambda _query: bytes(768 * 4))
    monkeypatch.setattr(
        "app.retrieval.fts_retriever._cosine_search",
        lambda conn, query_emb, limit, **kwargs: [("PIX-TG-0002", 0.9), ("PIX-TG-0001", 0.8)],
    )
    hits = FtsRetriever(db_path=hybrid_db).search("виджет", max_hits=5)

    assert hits
    assert any(reason.startswith("RRF(k=60)=") for reason in hits[0]["match_reason"])
    stated = float(
        next(reason.rsplit("=", 1)[1] for reason in hits[0]["match_reason"] if reason.startswith("RRF"))
    )
    assert hits[0]["score"] == pytest.approx(stated, abs=0.000001)


def test_flat_cosine_only_distribution_abstains_on_unrelated_question(
    hybrid_db, monkeypatch
):
    from app.retrieval.fts_retriever import FtsRetriever

    monkeypatch.setattr("app.retrieval.embedder.embed", lambda _query: bytes(768 * 4))
    monkeypatch.setattr(
        "app.retrieval.fts_retriever._cosine_search",
        lambda conn, query_emb, limit, **kwargs: [
            ("PIX-TG-0001", 0.99),
            ("PIX-TG-0002", 0.99),
            ("PIX-TG-0003", 0.99),
        ],
    )

    assert FtsRetriever(db_path=hybrid_db).search(
        "unrelated apple pie recipe", max_hits=5
    ) == []


def test_search_no_version_filter_returns_all(hybrid_db):
    from app.retrieval.fts_retriever import FtsRetriever
    r = FtsRetriever(db_path=hybrid_db)
    hits = r.search("виджет авторизация дашборд", max_hits=10)
    ids = {h["id"] for h in hits}
    assert len(ids) >= 2


def test_source_type_filter_is_applied_before_candidate_limit(tmp_path):
    from app.db import init_db, get_connection
    from app.retrieval.fts_retriever import FtsRetriever
    from tools.migrate_json_to_db import insert_case

    db_path = tmp_path / "crowded.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    try:
        for index in range(25):
            insert_case(conn, {
                "id": f"CASE-{index:03d}",
                "title": "PIX BI RLS официальный мануал " * 3,
                "solution": "RLS case",
                "source_type": "synthetic_case",
                "source_category": "synthetic_demo",
                "ref": f"sample://CASE-{index:03d}",
                "extra": {"synthetic": True},
            })
        insert_case(conn, {
            "id": "DOC-ONLY",
            "title": "PIX BI RLS",
            "solution": "Vendor documentation result",
            "source_type": "pixbi_documentation",
            "source_category": "synthetic_demo",
            "ref": "sample://DOC-ONLY",
            "extra": {"synthetic": True},
        })
        conn.commit()
    finally:
        conn.close()

    hits = FtsRetriever(db_path=db_path).search(
        "официальный мануал PIX BI по RLS",
        max_hits=8,
        source_types=["pixbi_documentation"],
    )

    assert [hit["id"] for hit in hits] == ["DOC-ONLY"]


def test_version_filter_is_applied_before_candidate_limit(tmp_path):
    from app.db import init_db, get_connection
    from app.retrieval.fts_retriever import FtsRetriever
    from tools.migrate_json_to_db import insert_case

    db_path = tmp_path / "version-crowded.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    try:
        for index in range(80):
            insert_case(conn, {
                "id": f"NEW-{index:03d}",
                "title": "RLS PIX BI security " * 4,
                "solution": "new version only",
                "source_type": "synthetic_case",
                "source_category": "synthetic_demo",
                "ref": f"sample://NEW-{index:03d}",
                "affects_versions": ["2.0"],
                "extra": {"synthetic": True},
            })
        insert_case(conn, {
            "id": "OLD-ELIGIBLE",
            "title": "RLS PIX BI",
            "solution": "eligible old version",
            "source_type": "synthetic_case",
            "source_category": "synthetic_demo",
            "ref": "sample://OLD-ELIGIBLE",
            "affects_versions": ["1.0"],
            "extra": {"synthetic": True},
        })
        conn.commit()
    finally:
        conn.close()

    hits = FtsRetriever(db_path=db_path).search(
        "RLS PIX BI", max_hits=8, version="1.0"
    )

    assert [hit["id"] for hit in hits] == ["OLD-ELIGIBLE"]
