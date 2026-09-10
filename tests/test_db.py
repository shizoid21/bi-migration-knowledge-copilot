from __future__ import annotations
import sqlite3
from pathlib import Path
import pytest


def test_init_db_creates_tables(tmp_path):
    from app.db import init_db, get_connection
    db_path = tmp_path / "test_kb.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "cases" in tables
    assert "topics" in tables
    assert "terms" in tables
    conn.close()


def test_init_db_creates_fts5(tmp_path):
    from app.db import init_db, get_connection
    db_path = tmp_path / "test_kb.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    vtables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%fts%'"
    ).fetchall()}
    assert "cases_fts" in vtables
    conn.close()


def test_get_connection_row_factory(tmp_path):
    from app.db import init_db, get_connection
    db_path = tmp_path / "test_kb.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    assert conn.row_factory == sqlite3.Row
    conn.close()
