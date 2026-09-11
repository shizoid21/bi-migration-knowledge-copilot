from __future__ import annotations
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
import pytest
import tools.intake.state as _st


@pytest.fixture(autouse=True)
def _patch_state(tmp_path, monkeypatch):
    monkeypatch.setattr(_st, "STATE_PATH", tmp_path / "state.json")


def test_get_returns_none_when_no_file():
    assert _st.get_last_id("123") is None


def test_set_and_get_roundtrip():
    _st.set_last_id("123", 999)
    assert _st.get_last_id("123") == 999


def test_multiple_chats_independent():
    _st.set_last_id("chat_a", 100)
    _st.set_last_id("chat_b", 200)
    assert _st.get_last_id("chat_a") == 100
    assert _st.get_last_id("chat_b") == 200


def test_checkpoint_scope_isolated_by_resolved_database(tmp_path):
    source_identity = "telegram-peer-sha256:same-peer"
    first = _st.checkpoint_scope_key(source_identity, tmp_path / "first.db")
    second = _st.checkpoint_scope_key(source_identity, tmp_path / "second.db")
    assert first != second
    assert source_identity not in first
    assert str(tmp_path) not in first
    _st.set_last_id(first, 100)
    _st.set_last_id(second, 7)
    assert _st.get_last_id(first) == 100
    assert _st.get_last_id(second) == 7


def test_legacy_global_cursor_is_not_imported_into_another_database(tmp_path):
    source_identity = "telegram-peer-sha256:legacy-peer"
    _st.set_last_id(source_identity, 100)
    scoped = _st.checkpoint_scope_key(source_identity, tmp_path / "new-target.db")
    assert _st.get_last_id(scoped) is None


def test_update_existing():
    _st.set_last_id("123", 100)
    _st.set_last_id("123", 200)
    assert _st.get_last_id("123") == 200


def test_checkpoint_never_regresses():
    _st.set_last_id("123", 200)
    assert _st.set_last_id("123", 100) == 200
    assert _st.get_last_id("123") == 200


def test_parallel_checkpoint_updates_merge_without_lost_writes():
    updates = [(f"peer-{index}", index) for index in range(1, 25)]
    updates.extend(("shared-peer", value) for value in range(1, 50))

    def store(item):
        key, value = item
        return _st.set_last_id(key, value)

    with ThreadPoolExecutor(max_workers=12) as executor:
        list(executor.map(store, reversed(updates)))

    assert _st.get_last_id("shared-peer") == 49
    for key, value in updates[:24]:
        assert _st.get_last_id(key) == value


def test_checkpoint_lock_serializes_separate_processes(tmp_path):
    state_path = tmp_path / "multiprocess-state.json"
    code = (
        "import sys; from pathlib import Path; "
        "import tools.intake.state as state; "
        "state.STATE_PATH=Path(sys.argv[1]); "
        "state.set_last_id('peer-' + sys.argv[2], int(sys.argv[2])); "
        "state.set_last_id('shared-peer', int(sys.argv[2]))"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(state_path), str(value)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for value in range(1, 25)
    ]
    failures = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        if process.returncode != 0:
            failures.append((process.returncode, stdout, stderr))
    assert failures == []

    original_path = _st.STATE_PATH
    try:
        _st.STATE_PATH = state_path
        assert _st.get_last_id("shared-peer") == 24
        for value in range(1, 25):
            assert _st.get_last_id(f"peer-{value}") == value
        assert len(json.loads(state_path.read_text(encoding="utf-8"))) == 25
    finally:
        _st.STATE_PATH = original_path


@pytest.mark.skipif(
    _st.os.name != "nt", reason="Windows sharing-lock retry is platform-specific"
)
def test_checkpoint_replace_retries_transient_windows_sharing_violation(monkeypatch):
    real_replace = _st.os.replace
    calls = 0

    def flaky_replace(source, destination):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("temporary sharing violation")
        real_replace(source, destination)

    monkeypatch.setattr(_st.os, "replace", flaky_replace)
    assert _st.set_last_id("peer", 9) == 9
    assert calls == 3
    assert _st.get_last_id("peer") == 9


def test_state_persists_only_pseudonymous_chat_key():
    chat = "@private-community"
    _st.set_last_id(chat, 42)
    raw = _st.STATE_PATH.read_text(encoding="utf-8")
    assert chat not in raw
    assert "sha256:" in raw
    assert raw.endswith("\n")


def test_legacy_state_key_is_read_and_migrated():
    _st.STATE_PATH.write_text(json.dumps({"legacy_chat": 12}), encoding="utf-8")
    assert _st.get_last_id("legacy_chat") == 12
    _st.set_last_id("legacy_chat", 13)
    data = json.loads(_st.STATE_PATH.read_text(encoding="utf-8"))
    assert "legacy_chat" not in data
    assert _st.get_last_id("legacy_chat") == 13


def test_state_reads_utf8_bom():
    key = _st._chat_key("чат")
    _st.STATE_PATH.write_text(json.dumps({key: 7}, ensure_ascii=False), encoding="utf-8-sig")
    assert _st.get_last_id("чат") == 7


@pytest.mark.parametrize("value", [-1, True, "12"])
def test_state_rejects_invalid_checkpoint(value):
    key = _st._chat_key("chat")
    _st.STATE_PATH.write_text(json.dumps({key: value}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative integer"):
        _st.get_last_id("chat")


def test_event_identity_is_stable_and_does_not_expose_source_values():
    key1 = _st.event_key("@private-community", 12345)
    key2 = _st.event_key("@PRIVATE-COMMUNITY", 12345)
    assert key1 == key2
    assert "private" not in key1
    assert "12345" not in key1
    assert len(key1) == 64


def test_content_fingerprint_is_order_independent_but_content_sensitive():
    first = {"id": 1, "reply_to_id": None, "date_iso": "2026-01-01", "text": "вопрос"}
    second = {"id": 2, "reply_to_id": 1, "date_iso": "2026-01-02", "text": "ответ"}
    assert _st.content_fingerprint([first, second]) == _st.content_fingerprint([second, first])
    changed = {**second, "text": "исправленный ответ"}
    assert _st.content_fingerprint([first, second]) != _st.content_fingerprint([first, changed])


def test_ingestion_event_roundtrip_contains_no_raw_source(in_memory_db):
    key = _st.event_key("@private-community", 12345)
    fingerprint = _st.content_fingerprint([{"id": 12345, "text": "секретный текст"}])
    _st.record_ingestion_event(in_memory_db, key, fingerprint, "off_topic")
    in_memory_db.commit()
    row = _st.get_ingestion_event(in_memory_db, key)
    assert row["status"] == "off_topic"
    serialized = " ".join(str(value) for value in row)
    assert "private-community" not in serialized
    assert "секретный текст" not in serialized


def test_replay_snapshot_is_bounded_and_marked_fail_closed(in_memory_db):
    key = _st.event_key("peer", 1)
    messages = [
        {"id": index, "date_iso": "2026-01-01", "text": "x" * 9_000}
        for index in range(1, 80)
    ]
    snapshot = _st.merge_thread_snapshot(in_memory_db, key, "peer", messages)
    assert snapshot.limit_exceeded is True
    assert len(snapshot) <= _st.MAX_REPLAY_MESSAGES
    assert sum(len(item["text"]) for item in snapshot) <= _st.MAX_REPLAY_CHARS
    assert all(len(item["text"]) <= _st.MAX_REPLAY_MESSAGE_CHARS for item in snapshot)
    assert any("sha256:" in item["text"] for item in snapshot)


def test_incomplete_retry_queue_increases_bounded_depth(in_memory_db):
    key = _st.event_key("peer", 20)
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "incomplete_context")
    _st.queue_ingestion_retry(in_memory_db, key, "peer", 20)
    first = _st.get_ingestion_retries(in_memory_db, "peer")
    assert first[0]["ancestor_depth"] == 16
    _st.queue_ingestion_retry(in_memory_db, key, "peer", 20)
    second = _st.get_ingestion_retries(in_memory_db, "peer")
    assert second[0]["ancestor_depth"] == 24
    for _ in range(20):
        _st.queue_ingestion_retry(in_memory_db, key, "peer", 20)
    assert _st.get_ingestion_retries(in_memory_db, "peer")[0][
        "ancestor_depth"
    ] == _st.MAX_RETRY_ANCESTOR_DEPTH
    _st.clear_ingestion_retry(in_memory_db, key)
    assert _st.get_ingestion_retries(in_memory_db, "peer") == []


def test_transient_retry_queue_stops_at_attempt_budget(in_memory_db):
    key = _st.event_key("peer", 21)
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "retry_pending")
    assert _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        21,
        retry_kind="extractor_transient",
        max_attempts=3,
    ) is True
    assert _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        21,
        retry_kind="extractor_transient",
        max_attempts=3,
    ) is True
    assert _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        21,
        retry_kind="extractor_transient",
        max_attempts=3,
    ) is False
    assert _st.get_ingestion_retries(in_memory_db, "peer") == []


def test_transient_retry_budget_resets_for_changed_source(in_memory_db):
    key = _st.event_key("peer", 22)
    _st.record_ingestion_event(in_memory_db, key, "first", "retry_pending")
    for _ in range(2):
        assert _st.queue_ingestion_retry(
            in_memory_db,
            key,
            "peer",
            22,
            retry_kind="extractor_transient",
            retry_fingerprint="first",
            max_attempts=3,
        ) is True
    assert _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        22,
        retry_kind="extractor_transient",
        retry_fingerprint="changed",
        max_attempts=3,
    ) is True
    retry = _st.get_ingestion_retries(in_memory_db, "peer")[0]
    assert retry["attempts"] == 1


def test_unreturned_retry_cas_does_not_resurrect_completed_event(in_memory_db):
    key = _st.event_key("peer", 23)
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "retry_pending")
    _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        23,
        retry_kind="extractor_transient",
        retry_fingerprint="fingerprint",
        max_attempts=3,
    )
    spec = _st.get_ingestion_retries(in_memory_db, "peer")[0]
    _st.clear_ingestion_retry(in_memory_db, key)
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "published")

    outcome = _st.advance_unreturned_ingestion_retry(
        in_memory_db, spec, "peer", max_attempts=3
    )
    assert outcome == "stale"
    assert _st.get_ingestion_retries(in_memory_db, "peer") == []
    assert _st.get_ingestion_event(in_memory_db, key)["status"] == "published"


def test_unreturned_retry_removes_stale_queue_for_completed_event(in_memory_db):
    key = _st.event_key("peer", 24)
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "retry_pending")
    _st.queue_ingestion_retry(
        in_memory_db,
        key,
        "peer",
        24,
        retry_kind="extractor_transient",
        retry_fingerprint="fingerprint",
        max_attempts=3,
    )
    spec = _st.get_ingestion_retries(in_memory_db, "peer")[0]
    _st.record_ingestion_event(in_memory_db, key, "fingerprint", "published")

    outcome = _st.advance_unreturned_ingestion_retry(
        in_memory_db, spec, "peer", max_attempts=3
    )
    assert outcome == "stale_removed"
    assert _st.get_ingestion_retries(in_memory_db, "peer") == []
    assert _st.get_ingestion_event(in_memory_db, key)["status"] == "published"


def test_unreturned_retry_removes_orphan_from_legacy_queue(in_memory_db):
    _st.ensure_retry_schema(in_memory_db)
    in_memory_db.execute("DROP TABLE ingestion_retries")
    in_memory_db.execute(
        """
        CREATE TABLE ingestion_retries (
            event_key TEXT PRIMARY KEY,
            source_identity TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            ancestor_depth INTEGER NOT NULL,
            attempts INTEGER NOT NULL,
            retry_kind TEXT NOT NULL,
            retry_fingerprint TEXT NOT NULL,
            updated_at TEXT
        )
        """
    )
    spec = {
        "event_key": "orphan",
        "source_message_id": 25,
        "ancestor_depth": 16,
        "attempts": 1,
        "retry_kind": "incomplete_context",
        "retry_fingerprint": "",
    }
    in_memory_db.execute(
        "INSERT INTO ingestion_retries VALUES (?, ?, ?, ?, ?, ?, ?, '')",
        (
            spec["event_key"],
            "peer",
            spec["source_message_id"],
            spec["ancestor_depth"],
            spec["attempts"],
            spec["retry_kind"],
            spec["retry_fingerprint"],
        ),
    )
    outcome = _st.advance_unreturned_ingestion_retry(
        in_memory_db, spec, "peer", max_attempts=8
    )
    assert outcome == "orphan_removed"
    in_memory_db.commit()
    assert in_memory_db.execute(
        "SELECT COUNT(*) FROM ingestion_retries"
    ).fetchone()[0] == 0


def test_retry_schema_migrates_legacy_table(in_memory_db):
    in_memory_db.execute("DROP TABLE IF EXISTS ingestion_retries")
    in_memory_db.execute(
        """
        CREATE TABLE ingestion_retries (
            event_key TEXT PRIMARY KEY,
            source_identity TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            ancestor_depth INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    _st.ensure_retry_schema(in_memory_db)
    columns = {
        row["name"]
        for row in in_memory_db.execute(
            "PRAGMA table_info(ingestion_retries)"
        ).fetchall()
    }
    assert {"retry_kind", "retry_fingerprint"} <= columns
