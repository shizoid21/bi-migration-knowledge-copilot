"""Regression tests for upgrading an actual pre-enrichment schema."""
import sqlite3

import pytest
from pathlib import Path


@pytest.fixture
def migrated_db(tmp_path):
    """A real legacy DB: no enrichment/publication columns and old FTS shape."""
    db_path = tmp_path / "kb.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE cases (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            problem TEXT DEFAULT '',
            solution TEXT DEFAULT '',
            example TEXT DEFAULT '',
            qv_analog TEXT DEFAULT '',
            version_notes TEXT DEFAULT '',
            confidence TEXT DEFAULT 'likely',
            source_type TEXT DEFAULT 'telegram',
            source_url TEXT DEFAULT '',
            ref TEXT DEFAULT '',
            extra TEXT DEFAULT '{}',
            created_at TEXT DEFAULT ''
        );
        CREATE VIRTUAL TABLE cases_fts USING fts5(
            id UNINDEXED, title, problem, solution, example, qv_analog,
            version_notes, content='cases', content_rowid='rowid'
        );
        INSERT INTO cases(id, title, problem, solution)
        VALUES ('LEGACY-1', 'Legacy searchable title', 'old problem', 'old solution');
        INSERT INTO cases_fts(
            rowid, id, title, problem, solution, example, qv_analog, version_notes
        )
        SELECT rowid, id, title, problem, solution, example, qv_analog, version_notes
        FROM cases;
        """
    )
    conn.commit()
    conn.close()
    return db_path


def test_new_columns_exist(migrated_db):
    from tools.migrate_schema_v2 import run_migration
    from app.db import get_connection
    run_migration(db_path=migrated_db)
    conn = get_connection(path=migrated_db)
    info = conn.execute("PRAGMA table_info(cases)").fetchall()
    names = {r["name"] for r in info}
    assert "context_summary" in names
    assert "tags" in names
    assert "affects_versions" in names
    assert "fixed_in_version" in names
    assert "embedding" in names
    assert "is_published" in names
    assert "source_category" in names
    conn.close()


def test_case_similarities_table_exists(migrated_db):
    from tools.migrate_schema_v2 import run_migration
    from app.db import get_connection
    run_migration(db_path=migrated_db)
    conn = get_connection(path=migrated_db)
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='case_similarities'"
    ).fetchone()
    assert row is not None
    conn.close()


def test_fts_searches_context_summary(migrated_db):
    from tools.migrate_schema_v2 import run_migration
    from app.db import get_connection
    run_migration(db_path=migrated_db)
    conn = get_connection(path=migrated_db)
    conn.execute(
        "INSERT INTO cases (id, title, problem, solution, context_summary) VALUES (?, ?, ?, ?, ?)",
        ("PIX-TEST-001", "Test case", "problem text", "solution text", "уникальный_контекст PIX BI дашборд"),
    )
    conn.commit()
    rows = conn.execute(
        "SELECT c.id FROM cases_fts JOIN cases c ON c.id = cases_fts.id WHERE cases_fts MATCH '\"уникальный_контекст\"'"
    ).fetchall()
    assert any(r["id"] == "PIX-TEST-001" for r in rows)
    conn.close()


def test_migration_preserves_and_reindexes_legacy_rows(migrated_db):
    from app.db import get_connection, validate_fts_index
    from tools.migrate_schema_v2 import run_migration

    run_migration(db_path=migrated_db)
    conn = get_connection(path=migrated_db)
    try:
        fts_columns = tuple(
            row["name"] for row in conn.execute("PRAGMA table_info(cases_fts)")
        )
        assert fts_columns[-2:] == ("context_summary", "tags")
        assert validate_fts_index(conn, require_all_content=True) == 1
        assert conn.execute(
            "SELECT id FROM cases_fts WHERE cases_fts MATCH 'Legacy'"
        ).fetchone()[0] == "LEGACY-1"
    finally:
        conn.close()


def test_init_db_heals_current_shape_but_empty_physical_index(tmp_path):
    from app.db import get_connection, init_db, validate_fts_index

    db_path = tmp_path / "stale.db"
    init_db(path=db_path)
    conn = get_connection(path=db_path)
    conn.execute(
        "INSERT INTO cases(id, title, source_category) VALUES (?, ?, ?)",
        ("CASE-1", "Searchable title", "synthetic_demo"),
    )
    conn.commit()
    conn.execute("INSERT INTO cases_fts(cases_fts) VALUES ('delete-all')")
    conn.commit()
    conn.close()

    init_db(path=db_path)
    conn = get_connection(path=db_path)
    try:
        assert validate_fts_index(conn, require_all_content=True) == 1
    finally:
        conn.close()


def test_migration_is_idempotent(migrated_db):
    from tools.migrate_schema_v2 import run_migration
    run_migration(db_path=migrated_db)
    run_migration(db_path=migrated_db)  # must not raise
