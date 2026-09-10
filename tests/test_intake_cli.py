from __future__ import annotations
import json
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
import tools.telegram_intake as _ti
import tools.intake.state as _state
from app.db import get_connection, init_db
from tools.intake.fetcher import FetchedMessages
from tools.telegram_intake import build_case


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


@pytest.fixture
def sample_msg():
    return {
        "id": 1001,
        "text": "Тест",
        "date_iso": "2026-06-19T10:00:00+00:00",
        "url": "https://example.invalid/community/1001",
        "sender_id": 42,
    }


@pytest.fixture
def sample_draft():
    return {
        "title": "IF внутри AGGR запрещён",
        "problem": "SUM(AGGR(IF(...))) ломается",
        "solution": "IF снаружи AGGR",
        "example": "SUM(IF(AGGR(COUNT(ID), Key)=1,1,0))",
        "qv_analog": "",
        "version_notes": "",
        "confidence": "confirmed",
        "risks": "Молчаливая потеря условия в SQL",
    }


def test_build_case_canonical_source_type(in_memory_db, sample_draft, sample_msg):
    case = build_case(sample_draft, sample_msg, in_memory_db)
    assert case["source_type"] == "community_case"
    assert case["source_category"] == "public_telegram_community"


def test_build_case_id_format(in_memory_db, sample_draft, sample_msg):
    case = build_case(sample_draft, sample_msg, in_memory_db)
    assert case["id"].startswith("PIX-TG-")
    assert len(case["id"]) == 11  # "PIX-TG-" (7) + "0001" (4)


def test_build_case_redacts_ref_by_default(in_memory_db, sample_draft, sample_msg):
    case = build_case(sample_draft, sample_msg, in_memory_db)
    assert case["ref"] == "local://telegram-intake/redacted"


def test_build_case_extra_redacts_msg_id(in_memory_db, sample_draft, sample_msg):
    case = build_case(sample_draft, sample_msg, in_memory_db)
    extra = case["extra"] if isinstance(case["extra"], dict) else json.loads(case["extra"])
    assert extra["provenance_redacted"] is True
    assert "from_telegram_msg_id" not in extra


def test_build_case_inherits_confidence(in_memory_db, sample_draft, sample_msg):
    case = build_case(sample_draft, sample_msg, in_memory_db)
    assert case["confidence"] == "confirmed"


def test_build_case_sequential_ids(in_memory_db, sample_draft, sample_msg):
    from tools.migrate_json_to_db import insert_case
    case1 = build_case(sample_draft, sample_msg, in_memory_db)
    insert_case(in_memory_db, case1)
    in_memory_db.commit()
    case2 = build_case(sample_draft, sample_msg, in_memory_db)
    assert case2["id"] != case1["id"]
    assert int(case2["id"].split("-")[2]) == int(case1["id"].split("-")[2]) + 1


def _args(**overrides):
    values = {
        "chat": "@synthetic-chat",
        "limit": 50,
        "since": None,
        "dry_run": False,
        "auto": False,
        "include_source_provenance": False,
        "ollama_url": "http://127.0.0.1:11434",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _message(
    message_id,
    text,
    reply_to_id=None,
    context_only=False,
    source_identity="",
    date_iso=None,
):
    return {
        "id": message_id,
        "text": text,
        "date_iso": date_iso or f"2026-06-19T10:{message_id:02d}:00+00:00",
        "url": f"https://example.invalid/community/{message_id}",
        "sender_id": 42,
        "reply_to_id": reply_to_id,
        "context_only": context_only,
        "source_identity": source_identity,
    }


_DEFAULT_SOURCE_IDENTITY = "telegram-peer-sha256:synthetic-peer"


def _fetched(messages, source_identity=_DEFAULT_SOURCE_IDENTITY, min_id=0):
    return FetchedMessages(
        messages,
        source_identity=source_identity,
        min_id=min_id,
    )


def _wire_db(monkeypatch, db_path):
    init_db(path=db_path)
    monkeypatch.setattr(
        _ti,
        "init_db",
        lambda *, path: None
        if Path(path) == db_path
        else pytest.fail("intake initialized an unexpected DB"),
    )
    monkeypatch.setattr(
        _ti,
        "get_connection",
        lambda *, path: get_connection(path=db_path)
        if Path(path) == db_path
        else pytest.fail("intake opened an unexpected DB"),
    )
    monkeypatch.setattr(_ti, "DEFAULT_INTAKE_DB_PATH", db_path)


def _draft(title):
    return {
        "title": title,
        "problem": "Проблема",
        "solution": "Решение",
        "example": "",
        "qv_analog": "",
        "version_notes": "",
        "confidence": "likely",
        "risks": "",
    }


@pytest.mark.parametrize("limit", [0, -1, 501, True, "50"])
def test_run_rejects_unbounded_or_invalid_limit(limit, monkeypatch):
    monkeypatch.setattr(
        _ti, "fetch_messages", lambda *args, **kwargs: pytest.fail("fetch attempted")
    )
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("confirmation requested")
    )
    with pytest.raises(ValueError, match="limit must be between"):
        _ti.run(_args(limit=limit))


def test_model_recipient_denial_precedes_confirmation_fetch_db_and_checkpoint(
    monkeypatch,
):
    from app.llm.ollama_client import PrivateModelRecipientError

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    monkeypatch.setattr(
        "builtins.input", lambda _prompt: pytest.fail("confirmation requested")
    )
    monkeypatch.setattr(
        _ti, "fetch_messages", lambda *args, **kwargs: pytest.fail("fetch attempted")
    )
    monkeypatch.setattr(
        _ti, "init_db", lambda *args, **kwargs: pytest.fail("database initialized")
    )
    monkeypatch.setattr(
        _ti, "get_connection", lambda *args, **kwargs: pytest.fail("database opened")
    )
    monkeypatch.setattr(
        _ti, "set_last_id", lambda *args, **kwargs: pytest.fail("checkpoint advanced")
    )

    with pytest.raises(PrivateModelRecipientError):
        _ti.run(_args())


def test_dry_run_ignores_invalid_model_recipient_and_requires_no_ack(monkeypatch):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *_args, **_kwargs: _fetched([]),
    )
    monkeypatch.setattr(
        _ti, "init_db", lambda *args, **kwargs: pytest.fail("database initialized")
    )
    monkeypatch.setattr(
        _ti, "get_connection", lambda *args, **kwargs: pytest.fail("database opened")
    )

    assert _ti.run(
        _args(
            dry_run=True,
            ollama_url="file:///invalid/private-model.sock",
        )
    ) == 0
    ambient_args = _args(dry_run=True)
    del ambient_args.ollama_url
    monkeypatch.setattr(
        _ti,
        "DEFAULT_EXTRACTOR_OLLAMA_URL",
        "file:///invalid/ambient-model.sock",
    )
    assert _ti.run(ambient_args) == 0


def test_run_advances_watermark_for_every_disposition_and_is_idempotent(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    messages = [
        _message(1, "off topic"),
        _message(2, "extract none"),
        _message(3, "review reject"),
        _message(4, "publish case"),
    ]
    fetch_calls = []

    def fake_fetch(chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None):
        resolved_min_id = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        fetch_calls.append((chat, limit, resolved_min_id, reverse))
        return _fetched(messages, min_id=resolved_min_id)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    checkpoints = []
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: checkpoints.append(value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: text != "off topic")

    def fake_extract(message, ollama_url=None):
        if message["text"] == "extract none":
            return None
        return _draft(message["text"])

    monkeypatch.setattr(_ti, "extract_draft", fake_extract)
    monkeypatch.setattr(
        _ti,
        "review_draft",
        lambda draft, auto: None if draft["title"] == "review reject" else draft,
    )

    assert _ti.run(_args()) == 0
    assert fetch_calls == [("@synthetic-chat", 50, 0, True)]
    assert checkpoints == [4]
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
        statuses = {
            row[0]
            for row in conn.execute("SELECT status FROM ingestion_events").fetchall()
        }
    assert statuses == {"off_topic", "extraction_none", "rejected", "published"}

    monkeypatch.setattr(
        _ti, "extract_draft", lambda message, ollama_url=None: pytest.fail("durable event was re-extracted")
    )
    monkeypatch.setattr(
        _ti, "review_draft", lambda draft, auto: pytest.fail("durable event was reviewed")
    )
    assert _ti.run(_args()) == 0
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ingestion_events").fetchone()[0] == 4


def test_committed_case_is_not_duplicated_when_checkpoint_write_failed(tmp_path, monkeypatch):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    messages = [_message(10, "publish case")]
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched(
            messages,
            min_id=kwargs["cursor_resolver"](_DEFAULT_SOURCE_IDENTITY),
        ),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    monkeypatch.setattr(
        _ti, "extract_draft", lambda message, ollama_url=None: _draft("case")
    )
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: (_ for _ in ()).throw(OSError("disk full"))
    )

    with pytest.raises(OSError, match="disk full"):
        _ti.run(_args(auto=True))
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ingestion_events").fetchone()[0] == 1

    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("duplicate extraction"),
    )
    monkeypatch.setattr(_ti, "set_last_id", lambda chat, value: value)
    assert _ti.run(_args(auto=True)) == 0
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1


def test_thread_extended_across_batches_updates_one_case(tmp_path, monkeypatch):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    cursor = {"value": 0}
    source_identity = "telegram-peer-sha256:stable-peer"
    same_second = "2026-06-19T10:00:00+00:00"
    root = _message(
        1,
        "PIX BI вопрос",
        source_identity=source_identity,
        date_iso=same_second,
    )
    reply_a = _message(
        2,
        "первый ответ A",
        reply_to_id=1,
        source_identity=source_identity,
        date_iso=same_second,
    )
    reply_b = _message(
        3,
        "второй ответ B",
        reply_to_id=1,
        source_identity=source_identity,
        date_iso=same_second,
    )
    extracted_texts = []

    def fake_fetch(chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None):
        resolved_min_id = cursor_resolver(source_identity)
        rows = (
            [root, reply_a]
            if resolved_min_id == 0
            else [{**root, "context_only": True}, reply_b]
        )
        return _fetched(rows, source_identity, resolved_min_id)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: cursor["value"])
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: cursor.update(value=value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    def fake_extract(message, ollama_url=None):
        extracted_texts.append(message["text"])
        return _draft("thread case")

    monkeypatch.setattr(_ti, "extract_draft", fake_extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(auto=True)) == 0
    assert cursor["value"] == 2
    with get_connection(path=db_path) as conn:
        case_id = conn.execute("SELECT id FROM cases").fetchone()["id"]
        conn.execute(
            "UPDATE cases SET context_summary=?, tags=?, affects_versions=?, "
            "fixed_in_version=?, embedding=? WHERE id=?",
            ("derived summary", '["tag"]', '["1.0"]', "2.0", b"vector", case_id),
        )
        conn.execute("INSERT INTO cases(id, title) VALUES (?, ?)", ("RELATED-1", "related"))
        conn.execute(
            "INSERT INTO case_similarities(case_id, related_id, score) VALUES (?, ?, ?)",
            (case_id, "RELATED-1", 0.9),
        )
        conn.commit()
    assert _ti.run(_args(auto=True)) == 0
    assert cursor["value"] == 3
    with get_connection(path=db_path) as conn:
        rows = conn.execute(
            "SELECT id, title, context_summary, tags, affects_versions, "
            "fixed_in_version, embedding FROM cases WHERE id=?",
            (case_id,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["title"] == "thread case"
        assert rows[0]["context_summary"] == ""
        assert rows[0]["tags"] == "[]"
        assert rows[0]["affects_versions"] == "[]"
        assert rows[0]["fixed_in_version"] is None
        assert rows[0]["embedding"] is None
        assert conn.execute("SELECT COUNT(*) FROM case_similarities").fetchone()[0] == 0
        event = conn.execute("SELECT status, case_id FROM ingestion_events").fetchone()
        assert event["status"] == "published"
        assert event["case_id"] == rows[0]["id"]
        snapshot = [
            (row["source_ordinal"], row["normalized_text"])
            for row in conn.execute(
                "SELECT source_ordinal, normalized_text "
                "FROM ingestion_thread_messages ORDER BY source_ordinal"
            ).fetchall()
        ]
        assert snapshot == [
            (1, "PIX BI вопрос"),
            (2, "первый ответ A"),
            (3, "второй ответ B"),
        ]
        snapshot_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(ingestion_thread_messages)"
            ).fetchall()
        }
        assert "message_id" not in snapshot_columns
    assert extracted_texts == [
        "PIX BI вопрос\n\nпервый ответ A",
        "PIX BI вопрос\n\nпервый ответ A\n\nвторой ответ B",
    ]


def test_reassigned_alias_resolves_new_peer_before_selecting_checkpoint(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    identity_a = "telegram-peer-sha256:peer-a"
    identity_b = "telegram-peer-sha256:peer-b"
    peer_batches = [
        (identity_a, [_message(100, "PIX BI peer A", source_identity=identity_a)]),
        (identity_b, [_message(1, "PIX BI peer B", source_identity=identity_b)]),
    ]
    fetch_cursors = []

    def fake_fetch(chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None):
        identity, rows = peer_batches.pop(0)
        resolved_min_id = cursor_resolver(identity)
        fetch_cursors.append((chat, identity, resolved_min_id))
        return _fetched(rows, identity, resolved_min_id)

    checkpoints = {}
    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: checkpoints.get(chat, 0))

    def set_checkpoint(chat, value):
        checkpoints[chat] = max(checkpoints.get(chat, 0), value)
        return checkpoints[chat]

    monkeypatch.setattr(_ti, "set_last_id", set_checkpoint)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: _draft(message["text"]),
    )
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(chat="@reassigned_alias", auto=True)) == 0
    assert _ti.run(_args(chat="@reassigned_alias", auto=True)) == 0
    assert fetch_cursors == [
        ("@reassigned_alias", identity_a, 0),
        ("@reassigned_alias", identity_b, 0),
    ]
    assert checkpoints == {
        _ti.checkpoint_scope_key(identity_a, db_path): 100,
        _ti.checkpoint_scope_key(identity_b, db_path): 1,
    }
    assert "@reassigned_alias" not in checkpoints
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM ingestion_events").fetchone()[0] == 2


def test_missing_parent_is_not_published_but_checkpoint_advances(tmp_path, monkeypatch):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    message = _message(20, "PIX BI ответ без вопроса", reply_to_id=19)
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched(
            [message],
            min_id=kwargs["cursor_resolver"](_DEFAULT_SOURCE_IDENTITY),
        ),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    checkpoints = []
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: checkpoints.append(value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("incomplete thread was extracted"),
    )

    assert _ti.run(_args()) == 0
    assert checkpoints == [20]
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM ingestion_events").fetchone()[0] == "incomplete_context"


def test_non_text_page_advances_checkpoint_without_extraction(tmp_path, monkeypatch):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched(
            [_message(30, "")],
            min_id=kwargs["cursor_resolver"](_DEFAULT_SOURCE_IDENTITY),
        ),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    checkpoints = []
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: checkpoints.append(value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("non-text extracted"),
    )
    assert _ti.run(_args()) == 0
    assert checkpoints == [30]


def test_dry_run_has_no_db_llm_review_or_checkpoint_writes(monkeypatch):
    calls = []

    def fake_fetch(chat, limit, min_id, reverse, cursor_resolver):
        calls.append(reverse)
        resolved_min_id = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        return _fetched([_message(1, "PIX BI candidate")], min_id=resolved_min_id)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    monkeypatch.setattr(_ti, "init_db", lambda: pytest.fail("dry-run initialized DB"))
    monkeypatch.setattr(_ti, "get_connection", lambda: pytest.fail("dry-run opened DB"))
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("dry-run used LLM"),
    )
    monkeypatch.setattr(_ti, "review_draft", lambda *args: pytest.fail("dry-run reviewed"))
    monkeypatch.setattr(_ti, "set_last_id", lambda *args: pytest.fail("dry-run wrote state"))
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("dry-run requested confirmation"))

    assert _ti.run(_args(dry_run=True)) == 0
    assert calls == [True]


def test_private_intake_default_is_separate_root_database():
    assert _ti.DEFAULT_INTAKE_DB_PATH == _ti.ROOT / "intake_kb.db"


def test_cli_defers_model_recipient_normalization_until_non_dry_run():
    args = _ti._build_parser().parse_args(
        [
            "--chat",
            "@synthetic-chat",
            "--ollama-url",
            "HTTPS://Model.Internal:8443/",
        ]
    )
    assert args.ollama_url == "HTTPS://Model.Internal:8443/"


def test_cli_model_recipient_error_is_generic_and_precedes_side_effects(
    monkeypatch,
    capsys,
):
    endpoint = "https://" + "operator" + ":" + "must-not-leak" + "@model.internal"
    monkeypatch.setattr(
        "builtins.input", lambda _prompt: pytest.fail("confirmation requested")
    )
    monkeypatch.setattr(
        _ti, "fetch_messages", lambda *args, **kwargs: pytest.fail("fetch attempted")
    )
    monkeypatch.setattr(
        _ti, "init_db", lambda *args, **kwargs: pytest.fail("database initialized")
    )
    monkeypatch.setattr(
        _ti, "get_connection", lambda *args, **kwargs: pytest.fail("database opened")
    )
    monkeypatch.setattr(
        _ti, "set_last_id", lambda *args, **kwargs: pytest.fail("checkpoint advanced")
    )
    with pytest.raises(SystemExit) as exit_info:
        _ti.main(
            ["--chat", "@synthetic-chat", "--ollama-url", endpoint]
        )
    assert exit_info.value.code == 2
    error = capsys.readouterr().err
    assert "invalid Ollama endpoint configuration" in error
    assert endpoint not in error


def test_cli_recipient_denial_is_clean_and_precedes_intake(monkeypatch, capsys):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            _ti,
            "fetch_messages",
            lambda *args, **kwargs: pytest.fail("fetch attempted"),
        )
        scoped.setattr(
            _ti,
            "init_db",
            lambda *args, **kwargs: pytest.fail("database initialized"),
        )
        with pytest.raises(SystemExit) as exit_info:
            _ti.main(["--chat", "@synthetic-chat"])

    assert exit_info.value.code == 2
    error = capsys.readouterr().err
    assert "Private model recipient is not approved" in error
    assert "127.0.0.1" not in error


def test_run_reuses_one_canonical_recipient_for_every_extraction(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    messages = [_message(1, "candidate one"), _message(2, "candidate two")]
    captured_urls = []

    def fake_fetch(*_args, **kwargs):
        # Changing the ambient variable after run() resolves its argument must
        # not redirect later per-row sends.
        monkeypatch.setenv("OLLAMA_URL", "https://unexpected.example")
        return _fetched(
            messages,
            min_id=kwargs["cursor_resolver"](_DEFAULT_SOURCE_IDENTITY),
        )

    def fake_extract(message, ollama_url=None):
        captured_urls.append(ollama_url)
        return _draft(message["text"])

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda _scope: 0)
    monkeypatch.setattr(_ti, "set_last_id", lambda _scope, value: value)
    monkeypatch.setattr(_ti, "is_candidate", lambda _text: True)
    monkeypatch.setattr(_ti, "extract_draft", fake_extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")

    assert _ti.run(
        _args(
            db=db_path,
            auto=True,
            ollama_url="HTTPS://Model.Internal:8443/",
        )
    ) == 0
    assert captured_urls == [
        "https://model.internal:8443",
        "https://model.internal:8443",
    ]


def test_dry_run_does_not_echo_raw_source_content(monkeypatch, capsys):
    secret = "PIX BI private-source-marker " + ("x" * 80)
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched([_message(91, secret)]),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    assert _ti.run(_args(chat="@raw-private-alias", dry_run=True)) == 0
    output = capsys.readouterr().out
    assert secret not in output
    assert "@raw-private-alias" not in output


def test_model_failure_is_quarantined_and_later_event_progresses(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    messages = [_message(1, "bad source"), _message(2, "good source")]
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched(
            messages,
            min_id=kwargs["cursor_resolver"](_DEFAULT_SOURCE_IDENTITY),
        ),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    checkpoints = []
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: checkpoints.append(value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)

    def extract(message, ollama_url=None):
        if message["text"] == "bad source":
            raise ValueError("malformed model schema with private output")
        return _draft("good case")

    monkeypatch.setattr(_ti, "extract_draft", extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)
    assert _ti.run(_args(db=db_path, auto=True)) == 0
    assert checkpoints == [2]
    with get_connection(path=db_path) as conn:
        statuses = [
            row["status"]
            for row in conn.execute(
                "SELECT status FROM ingestion_events ORDER BY processed_at, event_key"
            ).fetchall()
        ]
        assert sorted(statuses) == ["published", "quarantined"]
        assert conn.execute("SELECT COUNT(*) FROM cases WHERE is_published=1").fetchone()[0] == 1


def test_intake_retry_classifier_separates_transport_and_http_failures():
    request = httpx.Request("POST", "http://127.0.0.1:11434/api/generate")
    server_error = httpx.HTTPStatusError(
        "server error",
        request=request,
        response=httpx.Response(503, request=request),
    )
    bad_request = httpx.HTTPStatusError(
        "bad request",
        request=request,
        response=httpx.Response(400, request=request),
    )
    not_implemented = httpx.HTTPStatusError(
        "not implemented",
        request=request,
        response=httpx.Response(501, request=request),
    )
    rate_limited = httpx.HTTPStatusError(
        "rate limited",
        request=request,
        response=httpx.Response(429, request=request),
    )
    assert _ti._is_retryable_failure(httpx.TimeoutException("timeout")) is True
    assert _ti._is_retryable_failure(
        httpx.ConnectError("connection refused", request=request)
    ) is True
    assert _ti._is_retryable_failure(
        httpx.ReadError("connection reset", request=request)
    ) is True
    assert _ti._is_retryable_failure(
        httpx.RemoteProtocolError("truncated response", request=request)
    ) is True
    assert _ti._is_retryable_failure(
        httpx.ProxyError("proxy unavailable", request=request)
    ) is True
    assert _ti._is_retryable_failure(server_error) is True
    assert _ti._is_retryable_failure(rate_limited) is True
    assert _ti._is_retryable_failure(_ti.RetryableIntakeError("retry")) is True
    assert _ti._is_retryable_failure(bad_request) is False
    assert _ti._is_retryable_failure(not_implemented) is False
    assert _ti._is_retryable_failure(
        httpx.LocalProtocolError("invalid local request")
    ) is False
    assert _ti._is_retryable_failure(
        httpx.UnsupportedProtocol("unsupported scheme", request=request)
    ) is False
    assert _ti._is_retryable_failure(ValueError("poison record")) is False


def test_transient_extraction_failure_replays_after_checkpoint_and_recovers(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    cursor = {"value": 0}
    run_number = {"value": 0}

    def fake_fetch(
        chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None
    ):
        resolved = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        retries = retry_resolver(_DEFAULT_SOURCE_IDENTITY) if retry_resolver else []
        run_number["value"] += 1
        if run_number["value"] == 1:
            assert retries == []
            return _fetched([_message(10, "PIX BI transient source")], min_id=resolved)
        assert len(retries) == 1
        assert retries[0]["retry_kind"] == "extractor_transient"
        replay = {
            **_message(10, "PIX BI transient source"),
            "retry_event_key": retries[0]["event_key"],
            "retry_source_message_id": 10,
        }
        return _fetched([replay], min_id=resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda source_identity: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda source_identity, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)
    outcomes = [httpx.TimeoutException("timeout"), _draft("Recovered case")]

    def extract(message, ollama_url=None):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(_ti, "extract_draft", extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    assert cursor["value"] == 10
    with get_connection(path=db_path) as conn:
        event = conn.execute(
            "SELECT status, case_id FROM ingestion_events"
        ).fetchone()
        assert dict(event) == {"status": "retry_pending", "case_id": None}
        retry = conn.execute(
            "SELECT attempts, retry_kind FROM ingestion_retries"
        ).fetchone()
        assert dict(retry) == {"attempts": 1, "retry_kind": "extractor_transient"}

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    with get_connection(path=db_path) as conn:
        event = conn.execute(
            "SELECT status, case_id FROM ingestion_events"
        ).fetchone()
        assert event["status"] == "published"
        assert event["case_id"] is not None
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1"
        ).fetchone()[0] == 1


def test_transient_extraction_dead_letter_keeps_last_published_case(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    cursor = {"value": 0}
    run_number = {"value": 0}

    def fake_fetch(
        chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None
    ):
        resolved = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        retries = retry_resolver(_DEFAULT_SOURCE_IDENTITY) if retry_resolver else []
        run_number["value"] += 1
        if run_number["value"] == 1:
            row = _message(1, "PIX BI stable retirementtoken")
        elif run_number["value"] == 2:
            assert retries == []
            row = _message(1, "PIX BI changed source")
        else:
            assert len(retries) == 1
            row = {
                **_message(1, "PIX BI changed source"),
                "retry_event_key": retries[0]["event_key"],
                "retry_source_message_id": 1,
            }
        return _fetched([row], min_id=resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda source_identity: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda source_identity, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)

    def extract(message, ollama_url=None):
        if run_number["value"] == 1:
            return _draft("Stable retirementtoken")
        request = httpx.Request("POST", "http://127.0.0.1:11434/api/generate")
        raise httpx.ReadError("connection reset", request=request)

    monkeypatch.setattr(_ti, "extract_draft", extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    for _ in range(_ti.MAX_TRANSIENT_RETRY_ATTEMPTS):
        assert _ti.run(_args(db=db_path, auto=True)) == 0

    with get_connection(path=db_path) as conn:
        event = conn.execute(
            "SELECT status, case_id FROM ingestion_events"
        ).fetchone()
        assert event["status"] == "dead_letter"
        assert event["case_id"] is not None
        case = conn.execute(
            "SELECT is_published FROM cases WHERE id=?", (event["case_id"],)
        ).fetchone()
        assert case["is_published"] == 1
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM cases_fts WHERE cases_fts MATCH 'retirementtoken'"
        ).fetchone()[0] == 1


@pytest.mark.parametrize(
    ("outcome", "expected_status", "second_auto", "retires_previous"),
    [
        ("off_topic", "off_topic", True, False),
        ("extraction_none", "extraction_none", True, False),
        ("rejected", "rejected", False, True),
        ("extract_error", "quarantined", True, False),
        ("incomplete_context", "incomplete_context", True, False),
    ],
)
def test_only_reviewer_rejection_retires_previous_searchable_case(
    tmp_path,
    monkeypatch,
    outcome,
    expected_status,
    second_auto,
    retires_previous,
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    run_number = {"value": 0}
    cursor = {"value": 0}

    def fake_fetch(
        chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None
    ):
        run_number["value"] += 1
        resolved = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        if run_number["value"] == 1:
            message = _message(1, "publish source")
        else:
            message = _message(
                1,
                f"changed source {outcome}",
                reply_to_id=999 if outcome == "incomplete_context" else None,
            )
        return _fetched([message], min_id=resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda source_identity: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda source_identity, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(
        _ti,
        "is_candidate",
        lambda text: not (run_number["value"] == 2 and outcome == "off_topic"),
    )

    def extract(message, ollama_url=None):
        if run_number["value"] == 1:
            return _draft("Published retirementtoken")
        if outcome == "extraction_none":
            return None
        if outcome == "extract_error":
            raise ValueError("invalid extractor payload")
        return _draft("Changed candidate")

    monkeypatch.setattr(_ti, "extract_draft", extract)
    def review(draft, auto):
        if run_number["value"] == 2 and outcome == "rejected":
            assert auto is False
            return None
        return draft

    monkeypatch.setattr(_ti, "review_draft", review)

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    with get_connection(path=db_path) as conn:
        published = conn.execute(
            "SELECT id FROM cases WHERE is_published=1"
        ).fetchone()
        assert published is not None
        case_id = published["id"]
        assert conn.execute(
            "SELECT COUNT(*) FROM cases_fts "
            "WHERE cases_fts MATCH 'retirementtoken'"
        ).fetchone()[0] == 1

    assert _ti.run(_args(db=db_path, auto=second_auto)) == 0
    with get_connection(path=db_path) as conn:
        case = conn.execute(
            "SELECT id, title, is_published FROM cases WHERE id=?", (case_id,)
        ).fetchone()
        event = conn.execute(
            "SELECT status, case_id FROM ingestion_events"
        ).fetchone()
        assert case["is_published"] == (0 if retires_previous else 1)
        assert case["title"] == "Published retirementtoken"
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
        assert event["status"] == expected_status
        assert event["case_id"] == case_id
        assert conn.execute(
            "SELECT COUNT(*) FROM cases_fts "
            "WHERE cases_fts MATCH 'retirementtoken'"
        ).fetchone()[0] == (0 if retires_previous else 1)


def test_oversized_unreviewed_append_preserves_previous_searchable_case(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    run_number = {"value": 0}
    cursor = {"value": 0}

    def fake_fetch(
        chat, limit, min_id, reverse, cursor_resolver, retry_resolver=None
    ):
        run_number["value"] += 1
        resolved = cursor_resolver(_DEFAULT_SOURCE_IDENTITY)
        if run_number["value"] == 1:
            messages = [
                _message(
                    message_id,
                    "PIX BI " + "x" * 3_890,
                    reply_to_id=message_id - 1 if message_id > 1 else None,
                )
                for message_id in range(1, 9)
            ]
        else:
            messages = [
                _message(1, "PIX BI " + "x" * 3_890, context_only=True),
                _message(
                    9,
                    "PIX BI " + "y" * 1_000,
                    reply_to_id=1,
                ),
            ]
        model_input = "\n\n".join(message["text"] for message in messages)
        assert len(model_input) < _ti.MAX_MODEL_INPUT_CHARS
        assert all(
            len(message["text"]) < _state.MAX_REPLAY_MESSAGE_CHARS
            for message in messages
        )
        if run_number["value"] == 1:
            assert sum(len(message["text"]) for message in messages) <= (
                _state.MAX_REPLAY_CHARS
            )
        else:
            persisted_chars = 8 * len("PIX BI " + "x" * 3_890)
            assert persisted_chars + len(messages[-1]["text"]) > (
                _state.MAX_REPLAY_CHARS
            )
        return _fetched(messages, min_id=resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda source_identity: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda source_identity, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)

    def extract(message, ollama_url=None):
        if run_number["value"] == 1:
            return _draft("Approved retirementtoken")
        pytest.fail("oversized revision reached extraction")

    monkeypatch.setattr(_ti, "extract_draft", extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    with get_connection(path=db_path) as conn:
        published = conn.execute(
            "SELECT id FROM cases WHERE is_published=1"
        ).fetchone()
        assert published is not None
        case_id = published["id"]

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    with get_connection(path=db_path) as conn:
        event = conn.execute(
            "SELECT status, case_id FROM ingestion_events"
        ).fetchone()
        case = conn.execute(
            "SELECT title, is_published FROM cases WHERE id=?", (case_id,)
        ).fetchone()
        assert event["status"] == "quarantined"
        assert event["case_id"] == case_id
        assert case["title"] == "Approved retirementtoken"
        assert case["is_published"] == 1
        assert conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM cases_fts "
            "WHERE cases_fts MATCH 'retirementtoken'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM ingestion_thread_messages "
            "WHERE normalized_text LIKE '[replay omitted sha256:%'"
        ).fetchone()[0] == 1
    assert cursor["value"] == 9


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_run_does_not_catch_process_interruptions(tmp_path, monkeypatch, interrupt):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    monkeypatch.setattr(
        _ti,
        "fetch_messages",
        lambda *args, **kwargs: _fetched([_message(1, "candidate")]),
    )
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: 0)
    monkeypatch.setattr(_ti, "set_last_id", lambda *args: pytest.fail("checkpoint advanced"))
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)

    def interrupted(message, ollama_url=None):
        raise interrupt()

    monkeypatch.setattr(_ti, "extract_draft", interrupted)
    with pytest.raises(interrupt):
        _ti.run(_args(db=db_path))


def test_deep_incomplete_thread_is_retried_after_checkpoint_and_recovers(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    source_identity = "telegram-peer-sha256:deep-peer"
    cursor = {"value": 0}
    run_number = {"value": 0}
    extracted = []

    def chain(start):
        return [
            _message(
                message_id,
                f"node {message_id}",
                reply_to_id=message_id - 1 if message_id > 1 else None,
                context_only=message_id != 12,
                source_identity=source_identity,
            )
            for message_id in range(start, 13)
        ]

    def fake_fetch(
        chat,
        limit,
        min_id,
        reverse,
        cursor_resolver,
        retry_resolver=None,
    ):
        resolved = cursor_resolver(source_identity)
        retries = retry_resolver(source_identity) if retry_resolver else []
        run_number["value"] += 1
        if run_number["value"] == 1:
            assert retries == []
            return _fetched(chain(4), source_identity, resolved)
        assert len(retries) == 1
        assert retries[0]["source_message_id"] == 12
        assert retries[0]["ancestor_depth"] == 16
        rows = [
            {
                **message,
                "retry_event_key": retries[0]["event_key"],
                "retry_source_message_id": 12,
            }
            for message in chain(1)
        ]
        return _fetched(rows, source_identity, resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(_ti, "get_last_id", lambda chat: cursor["value"])
    monkeypatch.setattr(
        _ti, "set_last_id", lambda chat, value: cursor.update(value=value) or value
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(_ti, "is_candidate", lambda text: True)

    def extract(message, ollama_url=None):
        extracted.append(message["text"])
        return _draft("deep case")

    monkeypatch.setattr(_ti, "extract_draft", extract)
    monkeypatch.setattr(_ti, "review_draft", lambda draft, auto: draft)

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    assert cursor["value"] == 12
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT status FROM ingestion_events").fetchone()[0] == "incomplete_context"
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 1

    assert _ti.run(_args(db=db_path, auto=True)) == 0
    assert extracted == ["\n\n".join(f"node {message_id}" for message_id in range(1, 13))]
    with get_connection(path=db_path) as conn:
        assert conn.execute("SELECT status FROM ingestion_events").fetchone()[0] == "published"
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cases WHERE is_published=1").fetchone()[0] == 1


def test_unavailable_ancestor_retries_are_bounded_then_dead_letter(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    source_identity = "telegram-peer-sha256:missing-parent"
    cursor = {"value": 0}
    run_number = {"value": 0}

    def fake_fetch(
        chat,
        limit,
        min_id,
        reverse,
        cursor_resolver,
        retry_resolver=None,
    ):
        resolved = cursor_resolver(source_identity)
        retries = retry_resolver(source_identity) if retry_resolver else []
        run_number["value"] += 1
        row = _message(
            20,
            "PIX BI thread with unavailable ancestor",
            reply_to_id=999,
            source_identity=source_identity,
        )
        if run_number["value"] == 1:
            assert retries == []
        else:
            assert len(retries) == 1
            row.update(
                retry_event_key=retries[0]["event_key"],
                retry_source_message_id=20,
            )
        return _fetched([row], source_identity, resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda scoped_key: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda scoped_key, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("incomplete thread was extracted"),
    )

    for _ in range(_ti.MAX_ANCESTOR_RETRY_ATTEMPTS):
        assert _ti.run(_args(db=db_path, auto=True)) == 0

    with get_connection(path=db_path) as conn:
        event = conn.execute("SELECT status FROM ingestion_events").fetchone()
        assert event["status"] == "dead_letter"
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 0
    assert cursor["value"] == 20


def test_deleted_retry_source_advances_budget_and_cannot_starve_queue(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "intake.db"
    _wire_db(monkeypatch, db_path)
    source_identity = "telegram-peer-sha256:deleted-source"
    cursor = {"value": 0}
    run_number = {"value": 0}

    def fake_fetch(
        chat,
        limit,
        min_id,
        reverse,
        cursor_resolver,
        retry_resolver=None,
    ):
        resolved = cursor_resolver(source_identity)
        retries = retry_resolver(source_identity) if retry_resolver else []
        run_number["value"] += 1
        if run_number["value"] == 1:
            assert retries == []
            return _fetched(
                [
                    _message(
                        30,
                        "PIX BI source later deleted",
                        reply_to_id=999,
                        source_identity=source_identity,
                    )
                ],
                source_identity,
                resolved,
            )
        assert len(retries) == 1
        return _fetched([], source_identity, resolved)

    monkeypatch.setattr(_ti, "fetch_messages", fake_fetch)
    monkeypatch.setattr(
        _ti, "get_last_id", lambda scoped_key: cursor["value"]
    )
    monkeypatch.setattr(
        _ti,
        "set_last_id",
        lambda scoped_key, value: cursor.update(value=max(cursor["value"], value))
        or cursor["value"],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    monkeypatch.setattr(
        _ti,
        "extract_draft",
        lambda message, ollama_url=None: pytest.fail("incomplete thread was extracted"),
    )

    for _ in range(_ti.MAX_ANCESTOR_RETRY_ATTEMPTS):
        assert _ti.run(_args(db=db_path, auto=True)) == 0

    with get_connection(path=db_path) as conn:
        assert conn.execute(
            "SELECT status FROM ingestion_events"
        ).fetchone()["status"] == "dead_letter"
        assert conn.execute("SELECT COUNT(*) FROM ingestion_retries").fetchone()[0] == 0
    assert cursor["value"] == 30


def test_configure_utf8_stdio_reconfigures_output_streams(monkeypatch):
    class Stream:
        def __init__(self):
            self.calls = []

        def reconfigure(self, **kwargs):
            self.calls.append(kwargs)

    stdout = Stream()
    stderr = Stream()
    monkeypatch.setattr(_ti.sys, "stdout", stdout)
    monkeypatch.setattr(_ti.sys, "stderr", stderr)
    _ti._configure_utf8_stdio()
    assert stdout.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert stderr.calls == [{"encoding": "utf-8", "errors": "replace"}]
