from __future__ import annotations
import json
import pytest
from pathlib import Path
import sys
from unittest.mock import patch
from pydantic import ValidationError
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def client(tmp_path, sample_cases, monkeypatch):
    """FastAPI test client с in-memory DB."""
    from app.db import init_db, get_connection
    from tools.migrate_json_to_db import insert_case
    import app.db as db_module

    db_path = tmp_path / "test_kb.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    for c in sample_cases:
        extra = json.loads(c.get("extra", "{}"))
        extra["synthetic"] = True
        extra["evidence_level"] = "illustrative"
        extra["review_status"] = "synthetic_tested"
        row = {
            "id": c["id"], "title": c["title"],
            "problem": c["problem"], "solution": c["solution"],
            "example": c.get("example", ""),
            "qv_analog": c.get("qv_analog", ""),
            "version_notes": c.get("version_notes", ""),
            "confidence": "likely",
            "source_type": "synthetic_case",
            "source_category": "synthetic_demo",
            "source_url": "",
            "ref": f"sample://{c['id']}",
            "extra": json.dumps(extra),
        }
        insert_case(conn, row)
    conn.commit()
    conn.close()

    from fastapi.testclient import TestClient
    import importlib
    import app.main as main_module
    importlib.reload(main_module)
    with TestClient(main_module.app) as test_client:
        yield test_client


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_search_returns_hits(client):
    r = client.post("/api/search", json={"question": "AGGR"})
    assert r.status_code == 200
    data = r.json()
    assert "hits" in data
    assert len(data["hits"]) >= 1


def test_ask_returns_answer(client):
    r = client.post("/api/ask", json={"question": "Как использовать AGGR?"})
    assert r.status_code == 200
    data = r.json()
    assert "answer" in data
    assert data["answer"]  # не пустой


def test_ask_enforces_response_contract(client):
    with patch("app.main.composer.compose", return_value={"not": "the contract"}):
        with pytest.raises(ValidationError):
            client.post("/api/ask", json={"question": "AGGR"})
