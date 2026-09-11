from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


def test_public_fixture_is_explicitly_synthetic():
    from tools.build_sample_db import (
        PUBLIC_CONFIDENCE_LEVELS,
        PUBLIC_SOURCE_TYPES,
        load_sample_cases,
    )

    rows = load_sample_cases()
    assert len(rows) == 12
    assert all(row["extra"]["synthetic"] is True for row in rows)
    assert all(row["source_type"] in PUBLIC_SOURCE_TYPES for row in rows)
    assert all(row["extra"]["evidence_level"] == "illustrative" for row in rows)
    assert all(row["extra"]["review_status"] == "synthetic_tested" for row in rows)
    assert all(row["confidence"] in PUBLIC_CONFIDENCE_LEVELS for row in rows)


def test_sample_database_builds_and_indexes_every_row(tmp_path):
    from app.db import get_connection, validate_fts_index
    from tools.build_sample_db import build_database

    output = tmp_path / "demo.db"
    result = build_database(output=output)
    assert result["source"] == result["cases"] == result["fts"] == 12

    conn = get_connection(path=output)
    try:
        assert validate_fts_index(conn, require_all_content=True) == 12
    finally:
        conn.close()


def test_repeated_sample_builds_are_byte_identical(tmp_path, monkeypatch):
    from app.db import get_connection as real_get_connection
    from tools import build_sample_db

    clock_values = iter(
        (
            "2099-01-01 00:00:01",
            "2099-01-01 00:00:02",
            "2099-01-01 00:00:03",
            "2099-01-01 00:00:04",
        )
    )

    def get_connection_with_controlled_clock(path=None):
        conn = real_get_connection(path=path)
        timestamp = next(clock_values)
        conn.create_function("datetime", -1, lambda *_args: timestamp)
        return conn

    monkeypatch.setattr(
        build_sample_db,
        "get_connection",
        get_connection_with_controlled_clock,
    )

    first = tmp_path / "first.db"
    second = tmp_path / "second.db"
    build_sample_db.build_database(output=first)
    build_sample_db.build_database(output=second)

    assert first.read_bytes() == second.read_bytes()
    assert b"2099-01-01 00:00:" not in first.read_bytes()
    with sqlite3.connect(first) as conn:
        assert conn.execute(
            "SELECT DISTINCT created_at FROM cases"
        ).fetchall() == [(build_sample_db.PUBLIC_DEMO_CREATED_AT,)]


def test_stale_committed_wal_is_never_replayed_over_new_build(tmp_path):
    from tools.build_sample_db import build_database

    output = tmp_path / "demo.db"
    build_database(output=output)
    crash_writer = """
import os
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute(
    "UPDATE cases SET title='STALEMARKER' WHERE id='DEMO-CASE-001'"
)
conn.commit()
os._exit(0)
"""
    subprocess.run(
        [sys.executable, "-c", crash_writer, str(output)],
        check=True,
    )

    wal = Path(str(output) + "-wal")
    shm = Path(str(output) + "-shm")
    assert wal.exists() and wal.stat().st_size > 0
    assert shm.exists()
    family = (output, wal, shm)
    before = {path: path.read_bytes() for path in family}

    with pytest.raises(RuntimeError, match="Destination SQLite sidecar exists"):
        build_database(output=output)

    assert {path: path.read_bytes() for path in family} == before
    assert list(tmp_path.glob(f".{output.name}.*.building*")) == []


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_any_destination_sidecar_fails_closed_without_mutation(tmp_path, suffix):
    from tools.build_sample_db import build_database

    output = tmp_path / "demo.db"
    output.write_bytes(b"existing validated database placeholder")
    sidecar = Path(str(output) + suffix)
    sidecar.write_bytes(b"existing sidecar state")

    with pytest.raises(RuntimeError, match="Destination SQLite sidecar exists"):
        build_database(output=output)

    assert output.read_bytes() == b"existing validated database placeholder"
    assert sidecar.read_bytes() == b"existing sidecar state"
    assert list(tmp_path.glob(f".{output.name}.*.building*")) == []


def test_destination_sidecar_is_rechecked_immediately_before_publish(
    tmp_path, monkeypatch
):
    from tools import build_sample_db

    output = tmp_path / "demo.db"
    original = b"existing validated database placeholder"
    output.write_bytes(original)
    late_sidecar = Path(str(output) + "-wal")
    real_checkpoint = build_sample_db._checkpoint_or_fail
    checkpoint_count = 0

    def create_late_sidecar(conn):
        nonlocal checkpoint_count
        real_checkpoint(conn)
        checkpoint_count += 1
        if checkpoint_count == 2:
            late_sidecar.write_bytes(b"created by a concurrent destination user")

    monkeypatch.setattr(build_sample_db, "_checkpoint_or_fail", create_late_sidecar)
    with pytest.raises(RuntimeError, match="Destination SQLite sidecar exists"):
        build_sample_db.build_database(output=output)

    assert checkpoint_count == 2
    assert output.read_bytes() == original
    assert late_sidecar.read_bytes() == b"created by a concurrent destination user"
    assert list(tmp_path.glob(f".{output.name}.*.building*")) == []


def test_busy_wal_checkpoint_never_replaces_existing_output(tmp_path, monkeypatch):
    from tools import build_sample_db

    output = tmp_path / "demo.db"
    original = b"existing validated database placeholder"
    output.write_bytes(original)
    real_get_connection = build_sample_db.get_connection

    class BusyCursor:
        @staticmethod
        def fetchone():
            return (1, 1, 0)

    class BusyCheckpointConnection:
        def __init__(self, connection):
            self._connection = connection

        def __getattr__(self, name):
            return getattr(self._connection, name)

        def execute(self, statement, *args, **kwargs):
            if statement.strip().casefold() == "pragma wal_checkpoint(truncate)":
                return BusyCursor()
            return self._connection.execute(statement, *args, **kwargs)

    def busy_get_connection(path=None):
        return BusyCheckpointConnection(real_get_connection(path=path))

    monkeypatch.setattr(build_sample_db, "get_connection", busy_get_connection)
    with pytest.raises(RuntimeError, match="checkpoint was busy"):
        build_sample_db.build_database(output=output)

    assert output.read_bytes() == original
    assert list(tmp_path.glob(f".{output.name}.*.building*")) == []


def test_fts_validation_detects_empty_physical_index_despite_content_count(tmp_path):
    from app.db import FtsIndexError, get_connection, validate_fts_index
    from tools.build_sample_db import build_database

    output = tmp_path / "demo.db"
    build_database(output=output)
    conn = get_connection(path=output)
    try:
        # An external-content SELECT reads canonical rows, so this deliberately
        # remains 12 even after the physical term index is emptied.
        conn.execute("INSERT INTO cases_fts(cases_fts) VALUES ('delete-all')")
        assert conn.execute("SELECT COUNT(*) FROM cases_fts").fetchone()[0] == 12
        with pytest.raises(FtsIndexError):
            validate_fts_index(conn, require_all_content=True)
    finally:
        conn.close()


def test_fts_validation_uses_match_to_detect_stale_index_text(tmp_path):
    from app.db import FtsIndexError, get_connection, validate_fts_index
    from tools.build_sample_db import build_database

    output = tmp_path / "demo.db"
    build_database(output=output)
    conn = get_connection(path=output)
    try:
        case_id = conn.execute(
            "SELECT id FROM cases ORDER BY id LIMIT 1"
        ).fetchone()[0]
        conn.execute("DROP TRIGGER cases_au")
        conn.execute(
            "UPDATE cases SET title=? WHERE id=?",
            ("ftsvalidationuniquetoken", case_id),
        )
        conn.commit()

        # Document rowid coverage still agrees, but the canonical title was not
        # indexed. The per-row MATCH invariant must reject this stale index.
        with pytest.raises(FtsIndexError, match="not searchable"):
            validate_fts_index(conn)
    finally:
        conn.close()


def test_builder_rejects_non_synthetic_input(tmp_path):
    from tools.build_sample_db import load_sample_cases

    source = tmp_path / "unsafe.json"
    source.write_text(json.dumps({"synthetic": False, "cases": [{"id": "X"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="synthetic=true"):
        load_sample_cases(source)


def test_builder_default_output_does_not_inherit_runtime_db(monkeypatch, tmp_path):
    import inspect

    import app.db as db_module
    from tools import build_sample_db

    monkeypatch.setattr(db_module, "DB_PATH", tmp_path / "private-intake.db")
    default = inspect.signature(build_sample_db.build_database).parameters["output"].default
    assert default == build_sample_db.ROOT / "demo_kb.db"
    assert default != db_module.DB_PATH


def test_builder_rejects_row_without_public_classification(tmp_path):
    from tools.build_sample_db import load_sample_cases

    source = tmp_path / "unsafe.json"
    source.write_text(
        json.dumps({
            "synthetic": True,
            "cases": [{
                "id": "X",
                "title": "Synthetic-looking row",
                "source_category": "private",
                "ref": "sample://X",
                "extra": {"synthetic": True},
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="synthetic_demo"):
        load_sample_cases(source)


@pytest.mark.parametrize("source_type", ["community", "pixbi_documentation", "telegram"])
def test_builder_rejects_synthetic_rows_masquerading_as_real_sources(
    tmp_path, source_type
):
    from tools.build_sample_db import load_sample_cases

    source = tmp_path / "unsafe.json"
    source.write_text(
        json.dumps({
            "synthetic": True,
            "cases": [{
                "id": "X",
                "source_type": source_type,
                "source_category": "synthetic_demo",
                "confidence": "likely",
                "ref": "sample://X",
                "extra": {
                    "synthetic": True,
                    "evidence_level": "illustrative",
                    "review_status": "synthetic_tested",
                },
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="disallowed public source_type"):
        load_sample_cases(source)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("evidence_level", "verified", "evidence_level=illustrative"),
        ("review_status", "approved", "review_status=synthetic_tested"),
    ],
)
def test_builder_requires_explicit_synthetic_evidence_metadata(
    tmp_path, field, value, message
):
    from tools.build_sample_db import load_sample_cases

    extra = {
        "synthetic": True,
        "evidence_level": "illustrative",
        "review_status": "synthetic_tested",
    }
    extra[field] = value
    source = tmp_path / "unsafe.json"
    source.write_text(
        json.dumps({
            "synthetic": True,
            "cases": [{
                "id": "X",
                "source_type": "synthetic_case",
                "source_category": "synthetic_demo",
                "confidence": "likely",
                "ref": "sample://X",
                "extra": extra,
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=message):
        load_sample_cases(source)


@pytest.mark.parametrize("confidence", ["confirmed", "resolved", "high"])
def test_builder_rejects_overclaimed_synthetic_confidence(tmp_path, confidence):
    from tools.build_sample_db import load_sample_cases

    source = tmp_path / "unsafe.json"
    source.write_text(
        json.dumps({
            "synthetic": True,
            "cases": [{
                "id": "X",
                "source_type": "synthetic_case",
                "source_category": "synthetic_demo",
                "confidence": confidence,
                "ref": "sample://X",
                "extra": {
                    "synthetic": True,
                    "evidence_level": "illustrative",
                    "review_status": "synthetic_tested",
                },
            }],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="disallowed public confidence"):
        load_sample_cases(source)


def test_upsert_updates_source_text_and_invalidates_similarity(in_memory_db, sample_cases):
    from tools.migrate_json_to_db import upsert_case

    first, related = sample_cases
    assert upsert_case(in_memory_db, first) == "inserted"
    assert upsert_case(in_memory_db, related) == "inserted"
    in_memory_db.execute(
        "INSERT INTO case_similarities(case_id, related_id, score) VALUES (?, ?, ?)",
        (first["id"], related["id"], 0.9),
    )
    changed = {**first, "solution": "Обновлённое проверенное решение"}
    assert upsert_case(in_memory_db, changed) == "updated"
    assert in_memory_db.execute(
        "SELECT COUNT(*) FROM case_similarities WHERE case_id=?", (first["id"],)
    ).fetchone()[0] == 0
    assert upsert_case(in_memory_db, changed) == "unchanged"


def test_upsert_persists_derived_only_changes(in_memory_db, sample_cases):
    from tools.migrate_json_to_db import upsert_case

    original = {
        **sample_cases[0],
        "context_summary": "old summary",
        "tags": ["old"],
        "affects_versions": ["1.0"],
    }
    assert upsert_case(in_memory_db, original) == "inserted"
    in_memory_db.commit()

    changed = {
        **original,
        "context_summary": "new summary",
        "tags": ["new"],
        "affects_versions": ["2.0"],
        "fixed_in_version": "2.1",
    }
    assert upsert_case(in_memory_db, changed) == "updated"
    in_memory_db.commit()

    row = in_memory_db.execute(
        "SELECT context_summary, tags, affects_versions, fixed_in_version "
        "FROM cases WHERE id=?",
        (original["id"],),
    ).fetchone()
    assert row["context_summary"] == "new summary"
    assert json.loads(row["tags"]) == ["new"]
    assert json.loads(row["affects_versions"]) == ["2.0"]
    assert row["fixed_in_version"] == "2.1"
