"""Test API version filter: /api/ask_llm accepts version field and passes it to retriever."""
import json
import pytest
from pathlib import Path
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock


@pytest.fixture
def client(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.db import init_db
    from tools.migrate_schema_v2 import run_migration
    db_path = tmp_path / "kb.db"
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "1")
    init_db(path=db_path)
    run_migration(db_path=db_path)
    with patch("app.db.DB_PATH", db_path):
        from app.main import app
        with TestClient(app) as c:
            yield c


def test_ask_llm_accepts_version_field(client):
    """Test that /api/ask_llm accepts a version field in JSON body."""
    with patch("app.main.retriever") as mock_retriever, \
         patch("app.main.oll.ping", return_value={"reachable": False}):
        mock_retriever.search.return_value = []
        resp = client.post("/api/ask_llm", json={"question": "Как проверить BI-фильтр?", "version": "1.33"})
    assert resp.status_code == 200


def test_ask_llm_without_version_still_works(client):
    """Test backward compatibility: /api/ask_llm works without version field."""
    with patch("app.main.retriever") as mock_retriever, \
         patch("app.main.oll.ping", return_value={"reachable": False}):
        mock_retriever.search.return_value = []
        resp = client.post("/api/ask_llm", json={"question": "Как проверить BI-фильтр?"})
    assert resp.status_code == 200


def test_version_is_passed_to_retriever(client):
    """Test that version value is passed to retriever.search as a keyword argument."""
    with patch("app.main.retriever") as mock_retriever, \
         patch("app.main.oll.ping", return_value={"reachable": False}):
        mock_retriever.search.return_value = []
        client.post("/api/ask_llm", json={"question": "Как проверить BI-фильтр?", "version": "1.34"})

    call_kwargs = mock_retriever.search.call_args
    assert call_kwargs is not None
    # Check kwargs dict for version
    version_passed = call_kwargs.kwargs.get("version")
    assert version_passed == "1.34"


def test_deterministic_ask_passes_version_to_retriever(client):
    with patch("app.main.retriever") as mock_retriever:
        mock_retriever.search.return_value = []
        response = client.post("/api/ask", json={"question": "Как проверить BI-фильтр?", "version": "1.35"})

    assert response.status_code == 200
    assert mock_retriever.search.call_args.kwargs["version"] == "1.35"
