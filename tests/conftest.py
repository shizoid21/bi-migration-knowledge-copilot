"""Общие фикстуры для тестов KB+FTS."""
from __future__ import annotations
import json
from pathlib import Path
import pytest


@pytest.fixture
def in_memory_db(tmp_path):
    """SQLite test DB с полной схемой (app.db — единственный источник правды)."""
    from app.db import init_db, get_connection
    db_path = tmp_path / "test_kb.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    yield conn
    conn.close()


@pytest.fixture
def sample_cases():
    return [
        {
            "id": "PIX-TG-0001",
            "title": "AGGR вместо Sum в PIX BI",
            "problem": "Как перенести Sum({<Set>} Field) из QV в PIX BI",
            "solution": "Использовать AGGR(Sum(Field), {<Set>}) или AGGR-меру в Meta",
            "example": "AGGR(Sum(Sales), {<Year={2024}>})",
            "qv_analog": "Sum({<Year={2024}>} Sales)",
            "version_notes": "Работает с PIX BI 1.33+",
            "confidence": "confirmed",
            "source_type": "telegram",
            "source_url": "https://example.invalid/community/12345",
            "extra": json.dumps({
                "sections": {
                    "solution": "Использовать AGGR(Sum(Field), {<Set>}) или AGGR-меру в Meta",
                    "verification": "Сверить с ClickHouse",
                },
                "example": "AGGR(Sum(Sales), {<Year={2024}>})",
            }),
        },
        {
            "id": "PIX-TG-0002",
            "title": "Set Analysis в PIX BI",
            "problem": "Где в PIX аналог Set Analysis из QликView",
            "solution": "В PIX используются фильтры через AGGR или Meta-выражения",
            "example": "",
            "qv_analog": "{<Field={'Value'}>}",
            "version_notes": "",
            "confidence": "likely",
            "source_type": "telegram",
            "source_url": "",
            "extra": json.dumps({"sections": {"solution": "В PIX используются фильтры через AGGR"}, "example": ""}),
        },
    ]
