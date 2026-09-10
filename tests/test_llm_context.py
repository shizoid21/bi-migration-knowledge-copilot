import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sqlite3
from unittest.mock import patch, MagicMock

def _make_conn(solution_text: str):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE cases (
            id TEXT, problem TEXT, solution TEXT,
            example TEXT, qv_analog TEXT, version_notes TEXT, context_summary TEXT,
            is_published INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute(
        "INSERT INTO cases VALUES (?,?,?,?,?,?,?,?)",
        ("PIX-TG-001", "проблема", solution_text, "", "", "", "краткое резюме", 1)
    )
    conn.commit()
    return conn

def test_llm_context_includes_full_solution():
    long_solution = "Решение: " + "x" * 700
    hits = [{"id": "PIX-TG-001", "title": "Тест", "confidence": "confirmed", "source_type": "telegram"}]
    with patch("app.main.get_connection", return_value=_make_conn(long_solution)):
        from app.main import _llm_context
        result = _llm_context(hits, limit=1)
    # должно включать минимум 800 символов из solution (не 450)
    assert "x" * 600 in result

def test_llm_context_includes_context_summary():
    hits = [{"id": "PIX-TG-001", "title": "Тест", "confidence": "confirmed", "source_type": "telegram"}]
    with patch("app.main.get_connection", return_value=_make_conn("короткое решение")):
        from app.main import _llm_context
        result = _llm_context(hits, limit=1)
    assert "краткое резюме" in result
