"""Единственная точка соединения с SQLite KB.

DB_PATH — путь публичного demo runtime (ROOT/demo_kb.db по умолчанию).
init_db() создаёт схему при первом запуске.
get_connection() возвращает соединение с row_factory=Row.
"""
from __future__ import annotations
import os
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "demo_kb.db"
DB_PATH: Path = Path(os.environ.get("KB_DB_PATH", str(DEFAULT_DB_PATH))).expanduser()

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS cases (
        id            TEXT PRIMARY KEY,
        title         TEXT NOT NULL,
        problem       TEXT DEFAULT '',
        solution      TEXT DEFAULT '',
        example       TEXT DEFAULT '',
        qv_analog     TEXT DEFAULT '',
        version_notes TEXT DEFAULT '',
        confidence    TEXT DEFAULT 'likely',
        source_type   TEXT DEFAULT 'telegram',
        source_category TEXT DEFAULT 'public_telegram_community',
        source_url    TEXT DEFAULT '',
        ref           TEXT DEFAULT '',
        extra         TEXT DEFAULT '{}',
        created_at    TEXT DEFAULT (datetime('now')),
        context_summary TEXT DEFAULT '',
        tags            TEXT DEFAULT '[]',
        affects_versions TEXT DEFAULT '[]',
        fixed_in_version TEXT DEFAULT NULL,
        embedding       BLOB DEFAULT NULL,
        is_published    INTEGER NOT NULL DEFAULT 1 CHECK (is_published IN (0, 1))
    );
    CREATE VIRTUAL TABLE IF NOT EXISTS cases_fts USING fts5(
        id UNINDEXED,
        title,
        problem,
        solution,
        example,
        qv_analog,
        version_notes,
        context_summary,
        tags,
        content='cases',
        content_rowid='rowid'
    );
    CREATE TABLE IF NOT EXISTS topics (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        name      TEXT UNIQUE NOT NULL,
        parent_id INTEGER REFERENCES topics(id)
    );
    CREATE TABLE IF NOT EXISTS case_topics (
        case_id  TEXT REFERENCES cases(id) ON DELETE CASCADE,
        topic_id INTEGER REFERENCES topics(id),
        PRIMARY KEY (case_id, topic_id)
    );
    CREATE TABLE IF NOT EXISTS terms (
        term      TEXT PRIMARY KEY,
        canonical TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sources (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        type       TEXT,
        url        TEXT,
        fetched_at TEXT,
        message_id TEXT UNIQUE
    );
    CREATE TABLE IF NOT EXISTS ingestion_events (
        event_key          TEXT PRIMARY KEY,
        content_fingerprint TEXT NOT NULL,
        status             TEXT NOT NULL,
        case_id            TEXT REFERENCES cases(id) ON DELETE SET NULL,
        processed_at       TEXT DEFAULT (datetime('now'))
    );
    -- Local-only replay cache in the ignored kb.db. It deliberately stores no
    -- Telegram chat, user, or message identifiers; only pseudonymous keys and
    -- the minimum text/timestamp snapshot needed to merge later replies.
    CREATE TABLE IF NOT EXISTS ingestion_thread_messages (
        event_key      TEXT NOT NULL REFERENCES ingestion_events(event_key) ON DELETE CASCADE,
        message_key    TEXT NOT NULL,
        source_ordinal INTEGER,
        occurred_at    TEXT DEFAULT '',
        normalized_text TEXT DEFAULT '',
        PRIMARY KEY (event_key, message_key)
    );
    CREATE TABLE IF NOT EXISTS case_similarities (
        case_id    TEXT NOT NULL,
        related_id TEXT NOT NULL,
        score      REAL NOT NULL DEFAULT 0.0,
        PRIMARY KEY (case_id, related_id),
        FOREIGN KEY (case_id)    REFERENCES cases(id) ON DELETE CASCADE,
        FOREIGN KEY (related_id) REFERENCES cases(id) ON DELETE CASCADE
    );
"""

_CASE_COLUMN_MIGRATIONS = {
    "problem": "TEXT DEFAULT ''",
    "solution": "TEXT DEFAULT ''",
    "example": "TEXT DEFAULT ''",
    "qv_analog": "TEXT DEFAULT ''",
    "version_notes": "TEXT DEFAULT ''",
    "confidence": "TEXT DEFAULT 'likely'",
    "source_type": "TEXT DEFAULT 'telegram'",
    "source_category": "TEXT DEFAULT 'public_telegram_community'",
    "source_url": "TEXT DEFAULT ''",
    "ref": "TEXT DEFAULT ''",
    "extra": "TEXT DEFAULT '{}'",
    # SQLite does not allow a non-constant datetime() default in ADD COLUMN.
    # Existing legacy rows keep an explicitly unknown timestamp instead.
    "created_at": "TEXT DEFAULT ''",
    "context_summary": "TEXT DEFAULT ''",
    "tags": "TEXT DEFAULT '[]'",
    "affects_versions": "TEXT DEFAULT '[]'",
    "fixed_in_version": "TEXT DEFAULT NULL",
    "embedding": "BLOB DEFAULT NULL",
    "is_published": (
        "INTEGER NOT NULL DEFAULT 1 CHECK (is_published IN (0, 1))"
    ),
}

_FTS_COLUMNS = (
    "id",
    "title",
    "problem",
    "solution",
    "example",
    "qv_analog",
    "version_notes",
    "context_summary",
    "tags",
)

_FTS_CREATE = """
    CREATE VIRTUAL TABLE cases_fts USING fts5(
        id UNINDEXED,
        title,
        problem,
        solution,
        example,
        qv_analog,
        version_notes,
        context_summary,
        tags,
        content='cases',
        content_rowid='rowid'
    )
"""


class FtsIndexError(RuntimeError):
    """The FTS index does not match the set of published canonical rows."""


def _case_columns(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("PRAGMA table_info(cases)")}


def _migrate_case_columns(conn: sqlite3.Connection) -> None:
    columns = _case_columns(conn)
    missing_identity = {"id", "title"} - columns
    if missing_identity:
        raise RuntimeError(
            "Legacy cases table is missing required identity columns: "
            + ", ".join(sorted(missing_identity))
        )
    for name, definition in _CASE_COLUMN_MIGRATIONS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE cases ADD COLUMN {name} {definition}")
            columns.add(name)


def _fts_columns(conn: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(row["name"] for row in conn.execute("PRAGMA table_info(cases_fts)"))


def _rebuild_published_fts(conn: sqlite3.Connection) -> None:
    """Recreate FTS from published canonical rows only."""
    conn.execute("DROP TABLE IF EXISTS cases_fts")
    conn.execute(_FTS_CREATE)
    columns = ", ".join(_FTS_COLUMNS)
    conn.execute(
        f"INSERT INTO cases_fts(rowid, {columns}) "
        f"SELECT rowid, {columns} FROM cases WHERE is_published=1"
    )


def _indexed_fts_rowids(conn: sqlite3.Connection) -> set[int]:
    """Read physical document ids from the FTS vocabulary, not its content view."""
    conn.execute("DROP TABLE IF EXISTS temp.cases_fts_vocab")
    conn.execute(
        "CREATE VIRTUAL TABLE temp.cases_fts_vocab "
        "USING fts5vocab(main, cases_fts, instance)"
    )
    try:
        return {
            int(row[0])
            for row in conn.execute(
                "SELECT DISTINCT doc FROM temp.cases_fts_vocab"
            ).fetchall()
        }
    finally:
        conn.execute("DROP TABLE IF EXISTS temp.cases_fts_vocab")


def validate_fts_index(
    conn: sqlite3.Connection,
    *,
    require_all_content: bool = False,
) -> int:
    """Validate internal FTS integrity and searchable published-row coverage.

    ``SELECT COUNT(*) FROM cases_fts`` is intentionally not used: for an
    external-content FTS5 table it reads the canonical content table and can
    report success even when the physical search index is empty.

    ``require_all_content`` enables FTS5's external-content comparison. It is
    appropriate for the synthetic build, where every canonical row is
    published. A private working database may retain unpublished audit rows,
    so its deliberate partial index is checked with physical rowids instead.
    """
    if _fts_columns(conn) != _FTS_COLUMNS:
        raise FtsIndexError("FTS schema does not match the canonical contract")

    try:
        if require_all_content:
            conn.execute(
                "INSERT INTO cases_fts(cases_fts, rank) "
                "VALUES ('integrity-check', 1)"
            )
        else:
            conn.execute(
                "INSERT INTO cases_fts(cases_fts) VALUES ('integrity-check')"
            )
    except sqlite3.DatabaseError as exc:
        raise FtsIndexError("FTS5 integrity-check failed") from exc

    published = conn.execute(
        "SELECT rowid, title FROM cases WHERE is_published=1 ORDER BY rowid"
    ).fetchall()
    expected_rowids = {int(row["rowid"]) for row in published}
    actual_rowids = _indexed_fts_rowids(conn)
    if actual_rowids != expected_rowids:
        raise FtsIndexError(
            "physical FTS documents do not match published canonical rows"
        )

    # Exercise MATCH itself for every published row. Checking a title token
    # catches an index that has a document id but stale or missing text.
    for row in published:
        token = next(
            (part for part in re.findall(r"[^\W_]+", row["title"] or "") if part),
            None,
        )
        if token is None:
            raise FtsIndexError("published case title has no searchable token")
        match_query = f'"{token}"'
        found = conn.execute(
            "SELECT 1 FROM cases_fts "
            "WHERE cases_fts MATCH ? AND rowid=? LIMIT 1",
            (match_query, int(row["rowid"])),
        ).fetchone()
        if found is None:
            raise FtsIndexError("published case is not searchable by its title")
    return len(published)

_FTS_TRIGGERS = """
    DROP TRIGGER IF EXISTS cases_ai;
    CREATE TRIGGER cases_ai AFTER INSERT ON cases
    WHEN new.is_published = 1 BEGIN
        INSERT INTO cases_fts(rowid, id, title, problem, solution, example, qv_analog, version_notes, context_summary, tags)
        VALUES (new.rowid, new.id, new.title, new.problem, new.solution, new.example, new.qv_analog, new.version_notes, new.context_summary, new.tags);
    END;
    DROP TRIGGER IF EXISTS cases_ad;
    CREATE TRIGGER cases_ad AFTER DELETE ON cases
    WHEN old.is_published = 1 BEGIN
        INSERT INTO cases_fts(cases_fts, rowid, id, title, problem, solution, example, qv_analog, version_notes, context_summary, tags)
        VALUES ('delete', old.rowid, old.id, old.title, old.problem, old.solution, old.example, old.qv_analog, old.version_notes, old.context_summary, old.tags);
    END;
    DROP TRIGGER IF EXISTS cases_au;
    CREATE TRIGGER cases_au AFTER UPDATE ON cases BEGIN
        INSERT INTO cases_fts(cases_fts, rowid, id, title, problem, solution, example, qv_analog, version_notes, context_summary, tags)
        SELECT 'delete', old.rowid, old.id, old.title, old.problem, old.solution, old.example, old.qv_analog, old.version_notes, old.context_summary, old.tags
        WHERE old.is_published = 1;
        INSERT INTO cases_fts(rowid, id, title, problem, solution, example, qv_analog, version_notes, context_summary, tags)
        SELECT new.rowid, new.id, new.title, new.problem, new.solution, new.example, new.qv_analog, new.version_notes, new.context_summary, new.tags
        WHERE new.is_published = 1;
    END;
"""


def init_db(path: Path | None = None) -> None:
    """Create or safely upgrade the local schema; safe to call repeatedly."""
    conn = get_connection(path=path)
    try:
        conn.executescript(_SCHEMA)
        _migrate_case_columns(conn)

        snapshot_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(ingestion_thread_messages)"
            ).fetchall()
        }
        if "source_ordinal" not in snapshot_columns:
            conn.execute(
                "ALTER TABLE ingestion_thread_messages "
                "ADD COLUMN source_ordinal INTEGER"
            )

        if _fts_columns(conn) != _FTS_COLUMNS:
            _rebuild_published_fts(conn)
        conn.executescript(_FTS_TRIGGERS)

        # Heal an empty/stale current-shape index left by an interrupted legacy
        # migration. The physical-vocabulary check works with retained
        # unpublished audit rows, unlike external-content COUNT(*).
        try:
            validate_fts_index(conn)
        except FtsIndexError:
            _rebuild_published_fts(conn)
            conn.executescript(_FTS_TRIGGERS)
            validate_fts_index(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def retire_case(conn: sqlite3.Connection, case_id: str | None) -> bool:
    """Retire the last approved case after its replacement is explicitly rejected.

    The canonical row remains available for audit. The caller owns the surrounding
    transaction so the rejection and publication-state change commit atomically.
    """
    if not case_id:
        return False
    cursor = conn.execute(
        "UPDATE cases SET is_published=0 WHERE id=? AND is_published=1",
        (case_id,),
    )
    if cursor.rowcount:
        conn.execute(
            "DELETE FROM case_similarities WHERE case_id=? OR related_id=?",
            (case_id, case_id),
        )
    return bool(cursor.rowcount)


def get_connection(path: Path | None = None) -> sqlite3.Connection:
    """Открыть соединение с row_factory=Row."""
    conn = sqlite3.connect(str(path or DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn
