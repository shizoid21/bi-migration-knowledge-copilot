import json
import httpx
import pytest
from unittest.mock import patch
from pathlib import Path


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


@pytest.fixture
def enrichment_db(tmp_path):
    from app.db import init_db, get_connection
    from tools.migrate_schema_v2 import run_migration
    db_path = tmp_path / "kb.db"
    init_db(path=db_path)
    run_migration(db_path=db_path)
    conn = get_connection(path=db_path)
    conn.execute(
        "INSERT INTO cases (id, title, problem, solution, context_summary) VALUES (?, ?, ?, ?, ?)",
        ("PIX-TG-0001", "Виджет не обновляется", "После смены фильтра данные не обновляются", "Очистить кеш браузера", ""),
    )
    conn.execute(
        "INSERT INTO cases (id, title, problem, solution, context_summary) VALUES (?, ?, ?, ?, ?)",
        ("PIX-TG-0002", "Ошибка авторизации", "Пользователь не может войти в PIX BI", "Сбросить пароль в Meta", ""),
    )
    conn.commit()
    conn.close()
    return db_path


def _fake_llm_response(case, ollama_url=None):
    return {
        "context_summary": "Кейс о проблемах с кешем в виджетах PIX BI.",
        "tags": ["виджет", "кеш", "браузер"],
        "affects_versions": ["1.33"],
        "fixed_in_version": None,
    }


def test_call_llm_returns_dict_on_success(monkeypatch):
    envelope = {
        "done": True,
        "model": "qwen3:14b",
        "total_duration": 1,
        "response": '{"context_summary": "test", "tags": ["a"], "affects_versions": [], "fixed_in_version": null}'
    }
    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value=envelope,
    ) as post:
        from tools.enrich_cases import _call_llm
        result = _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
            ollama_url="http://localhost:11434",
        )
    assert result is not None
    assert result["context_summary"] == "test"
    assert result["tags"] == ["a"]
    assert post.call_args.kwargs["max_response_bytes"] == 128 * 1024
    assert post.call_args.kwargs["json_payload"]["prompt"]


def test_call_llm_marks_timeout_as_retryable():
    import httpx
    with patch(
        "tools.enrich_cases.post_json_bounded",
        side_effect=httpx.TimeoutException("timeout"),
    ):
        from tools.enrich_cases import RetryableEnrichmentError, _call_llm
        with pytest.raises(RetryableEnrichmentError):
            _call_llm(
                {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
                ollama_url="http://localhost:11434",
            )


@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError, httpx.ProxyError],
)
def test_call_llm_marks_remote_transport_interruptions_retryable(error_type):
    import httpx
    from tools.enrich_cases import RetryableEnrichmentError, _call_llm

    request = httpx.Request("POST", "http://localhost:11434/api/generate")
    with patch(
        "tools.enrich_cases.post_json_bounded",
        side_effect=error_type("transport", request=request),
    ):
        with pytest.raises(RetryableEnrichmentError):
            _call_llm(
                {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
            )


@pytest.mark.parametrize(
    "error",
    [
        httpx.LocalProtocolError("invalid local request"),
        httpx.UnsupportedProtocol(
            "unsupported scheme",
            request=httpx.Request("POST", "ftp://localhost/generate"),
        ),
    ],
)
def test_call_llm_treats_local_protocol_configuration_as_nonretryable(error):
    from tools.enrich_cases import _call_llm

    with patch("tools.enrich_cases.post_json_bounded", side_effect=error):
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is None


@pytest.mark.parametrize(
    ("status_code", "retryable"), [(503, True), (429, True), (408, True), (400, False)]
)
def test_call_llm_classifies_http_status(status_code, retryable):
    import httpx
    from tools.enrich_cases import RetryableEnrichmentError, _call_llm

    request = httpx.Request("POST", "http://localhost:11434/api/generate")
    response = httpx.Response(status_code, request=request)
    error = httpx.HTTPStatusError("status", request=request, response=response)
    with patch("tools.enrich_cases.post_json_bounded", side_effect=error):
        if retryable:
            with pytest.raises(RetryableEnrichmentError):
                _call_llm(
                    {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
                )
        else:
            assert _call_llm(
                {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
            ) is None


def test_call_llm_strips_markdown_fences():
    envelope = {
        "done": True,
        "response": '```json\n{"context_summary": "x", "tags": [], "affects_versions": [], "fixed_in_version": null}\n```'
    }

    with patch("tools.enrich_cases.post_json_bounded", return_value=envelope):
        from tools.enrich_cases import _call_llm
        result = _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
            ollama_url="http://localhost:11434",
        )
    assert result is not None
    assert result["context_summary"] == "x"


@pytest.mark.parametrize(
    "envelope",
    [
        {
            "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}'
        },
        {
            "done": False,
            "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}',
        },
        {
            "done": 1,
            "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}',
        },
        {
            "done": "true",
            "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}',
        },
        {"done": True, "response": {}},
    ],
)
def test_call_llm_rejects_incomplete_or_malformed_generate_envelope(envelope):
    from tools.enrich_cases import _call_llm

    with patch("tools.enrich_cases.post_json_bounded", return_value=envelope):
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is None


@pytest.mark.parametrize(
    "inner_json",
    [
        (
            '{"context_summary":"first","context_summary":"second",'
            '"tags":[],"affects_versions":[],"fixed_in_version":null}'
        ),
        (
            '{"context_summary":"ok","tags":[NaN],'
            '"affects_versions":[],"fixed_in_version":null}'
        ),
    ],
)
def test_call_llm_rejects_ambiguous_inner_json(inner_json):
    from tools.enrich_cases import _call_llm

    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value={"done": True, "response": inner_json},
    ):
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is None


_INVALID_OLLAMA_ORIGINS = [
    "file:///private/model.sock",
    "http://model.invalid/private",
    "http://model.invalid?route=wrong",
    "http://model.invalid#fragment",
    "http://model.invalid:wrong",
    " http://model.invalid",
    "http://model.invalid/\n",
    "https://operator:" + "not-a-real-value" + "@model.invalid",
]


@pytest.mark.parametrize("endpoint", _INVALID_OLLAMA_ORIGINS)
def test_call_llm_rejects_invalid_origin_before_transport(endpoint):
    from tools.enrich_cases import _call_llm

    with patch("tools.enrich_cases.post_json_bounded") as post:
        result = _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
            ollama_url=endpoint,
        )

    assert result is None
    post.assert_not_called()


def test_call_llm_requires_ack_for_plaintext_loopback(monkeypatch):
    from tools.enrich_cases import _call_llm

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("tools.enrich_cases.post_json_bounded") as post:
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is None
    post.assert_not_called()


def test_call_llm_rejects_remote_plaintext_even_with_ack():
    from tools.enrich_cases import _call_llm

    with patch("tools.enrich_cases.post_json_bounded") as post:
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
            ollama_url="http://model.internal:11434",
        ) is None
    post.assert_not_called()


def test_call_llm_allows_https_without_loopback_ack(monkeypatch):
    from tools.enrich_cases import _call_llm

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    envelope = {
        "done": True,
        "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}'
    }
    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value=envelope,
    ) as post:
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""},
            ollama_url="https://model.internal:11434",
        ) is not None
    post.assert_called_once()


@pytest.mark.parametrize(
    "error_type",
    ["BoundedHTTPResponseTooLarge", "BoundedHTTPResponseInvalid"],
)
def test_call_llm_treats_bounded_response_failure_as_invalid(error_type):
    import app.httpx_transport as transport
    from tools.enrich_cases import _call_llm

    with patch(
        "tools.enrich_cases.post_json_bounded",
        side_effect=getattr(transport, error_type)(),
    ):
        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is None


def test_enrich_all_updates_db(enrichment_db):
    from app.db import get_connection

    with patch("tools.enrich_cases._call_llm", side_effect=_fake_llm_response), \
         patch("tools.enrich_cases._call_embedding", return_value=b"\x00" * (768 * 4)):
        from tools.enrich_cases import enrich_all
        enrich_all(ollama_url="http://localhost:11434", db_path=enrichment_db)

    conn = get_connection(path=enrichment_db)
    row = conn.execute("SELECT context_summary, tags FROM cases WHERE id='PIX-TG-0001'").fetchone()
    assert row["context_summary"] != ""
    tags = json.loads(row["tags"])
    assert isinstance(tags, list) and len(tags) > 0
    conn.close()


def test_enrich_all_skips_already_enriched(enrichment_db):
    from app.db import get_connection
    conn = get_connection(path=enrichment_db)
    conn.execute("UPDATE cases SET context_summary='already done' WHERE id='PIX-TG-0001'")
    conn.commit()
    conn.close()

    call_count = {"n": 0}
    def counting_llm(case, ollama_url):
        call_count["n"] += 1
        return _fake_llm_response(case)

    with patch("tools.enrich_cases._call_llm", side_effect=counting_llm), \
         patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        from tools.enrich_cases import enrich_all
        enrich_all(ollama_url="http://localhost:11434", db_path=enrichment_db)

    assert call_count["n"] == 1  # only PIX-TG-0002, not PIX-TG-0001


def test_find_related_returns_list(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import _find_related
    conn = get_connection(path=enrichment_db)
    result = _find_related(conn, "PIX-TG-0001", '["виджет", "кеш"]', "Виджет не обновляется", limit=3)
    assert isinstance(result, list)
    assert "PIX-TG-0001" not in result  # не возвращает себя
    conn.close()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {
            "context_summary": "summary",
            "tags": [],
            "affects_versions": [],
            "fixed_in_version": None,
            "extra": "forbidden",
        },
        {
            "context_summary": "summary",
            "tags": "not-a-list",
            "affects_versions": [],
            "fixed_in_version": None,
        },
        {
            "context_summary": "unsafe\x1b[31m",
            "tags": [],
            "affects_versions": [],
            "fixed_in_version": None,
        },
        {
            "context_summary": "summary",
            "tags": [42],
            "affects_versions": [],
            "fixed_in_version": None,
        },
    ],
)
def test_validate_enrichment_rejects_bad_closed_schema(payload):
    from tools.enrich_cases import EnrichmentValidationError, validate_enrichment

    with pytest.raises(EnrichmentValidationError):
        validate_enrichment(payload)


def test_enrichment_bad_row_is_quarantined_and_later_row_continues(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    with patch(
        "tools.enrich_cases._call_llm",
        side_effect=[None, _fake_llm_response({})],
    ), patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        enrich_all(db_path=enrichment_db)

    with get_connection(path=enrichment_db) as conn:
        first = conn.execute(
            "SELECT context_summary FROM cases WHERE id='PIX-TG-0001'"
        ).fetchone()
        second = conn.execute(
            "SELECT context_summary FROM cases WHERE id='PIX-TG-0002'"
        ).fetchone()
        quarantine = conn.execute(
            "SELECT reason_code FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert first["context_summary"] == ""
        assert second["context_summary"] != ""
        assert quarantine["reason_code"] == "invalid_model_output"


def test_incomplete_generate_envelope_is_quarantined(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    envelope = {
        "done": False,
        "response": '{"context_summary":"partial","tags":[],"affects_versions":[],"fixed_in_version":null}',
    }
    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value=envelope,
    ), patch("tools.enrich_cases._call_embedding") as embedding:
        enrich_all(db_path=enrichment_db)

    embedding.assert_not_called()
    with get_connection(path=enrichment_db) as conn:
        rows = conn.execute(
            "SELECT case_id, reason_code FROM enrichment_quarantine ORDER BY case_id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("PIX-TG-0001", "invalid_model_output"),
        ("PIX-TG-0002", "invalid_model_output"),
    ]


def test_enrichment_quarantine_retries_only_after_source_changes(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    with patch("tools.enrich_cases._call_llm", return_value=None):
        enrich_all(db_path=enrichment_db)

    with patch("tools.enrich_cases._call_llm") as llm:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET problem=problem || ' changed' WHERE id='PIX-TG-0001'"
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        enrich_all(db_path=enrichment_db)
        assert llm.call_count == 1

    with get_connection(path=enrichment_db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()[0] == 0


def test_metadata_quarantine_reopens_only_for_relevant_model_change(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch("tools.enrich_cases._call_llm", return_value=None):
        enrich_all(db_path=enrichment_db)

    with patch("tools.enrich_cases.EMBED_MODEL", "another-embedding-model"), patch(
        "tools.enrich_cases._call_llm"
    ) as llm:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()

    with patch("tools.enrich_cases._LLM_MODEL", "corrected-metadata-model"), patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        enrich_all(db_path=enrichment_db)
        llm.assert_called_once()


def test_metadata_quarantine_reopens_for_endpoint_change(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch("tools.enrich_cases._call_llm", return_value=None):
        enrich_all(ollama_url="http://127.0.0.1:11434", db_path=enrichment_db)

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        enrich_all(ollama_url="http://127.0.0.1:22434", db_path=enrichment_db)
        llm.assert_called_once()


def test_transient_enrichment_failure_is_retried_next_run(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import RetryableEnrichmentError, enrich_all

    first_run = [
        RetryableEnrichmentError("temporary outage"),
        _fake_llm_response({}),
    ]
    with patch("tools.enrich_cases._call_llm", side_effect=first_run), patch(
        "tools.enrich_cases._call_embedding", return_value=b"vector"
    ):
        enrich_all(db_path=enrichment_db)

    with get_connection(path=enrichment_db) as conn:
        failure = conn.execute(
            "SELECT failure_class, attempts FROM enrichment_quarantine "
            "WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {"failure_class": "transient", "attempts": 1}
        assert conn.execute(
            "SELECT is_published, context_summary FROM cases WHERE id='PIX-TG-0001'"
        ).fetchone()["is_published"] == 1

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch("tools.enrich_cases._call_embedding", return_value=b"vector"):
        enrich_all(db_path=enrichment_db)
        assert llm.call_count == 1

    with get_connection(path=enrichment_db) as conn:
        assert conn.execute(
            "SELECT context_summary FROM cases WHERE id='PIX-TG-0001'"
        ).fetchone()[0]
        assert conn.execute(
            "SELECT COUNT(*) FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()[0] == 0


def test_transient_enrichment_failure_dead_letters_at_bounded_limit(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import (
        MAX_TRANSIENT_ENRICHMENT_ATTEMPTS,
        RetryableEnrichmentError,
        enrich_all,
    )

    calls = {"count": 0}

    def unavailable(*args, **kwargs):
        calls["count"] += 1
        raise RetryableEnrichmentError("temporary outage")

    for _ in range(MAX_TRANSIENT_ENRICHMENT_ATTEMPTS):
        with patch("tools.enrich_cases._call_llm", side_effect=unavailable):
            enrich_all(db_path=enrichment_db)
    calls_at_limit = calls["count"]
    with patch("tools.enrich_cases._call_llm", side_effect=unavailable):
        enrich_all(db_path=enrichment_db)
    assert calls["count"] == calls_at_limit

    with get_connection(path=enrichment_db) as conn:
        failure = conn.execute(
            "SELECT failure_class, attempts, reason_code FROM enrichment_quarantine "
            "WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {
            "failure_class": "dead_letter",
            "attempts": MAX_TRANSIENT_ENRICHMENT_ATTEMPTS,
            "reason_code": "transient_retry_exhausted",
        }
        case = conn.execute(
            "SELECT is_published, context_summary FROM cases WHERE id='PIX-TG-0001'"
        ).fetchone()
        assert case["is_published"] == 1
        assert case["context_summary"] == ""


def test_missing_embedding_retries_without_repeating_llm(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import RetryableEnrichmentError, enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch(
        "tools.enrich_cases._call_embedding",
        side_effect=RetryableEnrichmentError("embedding unavailable"),
    ):
        enrich_all(db_path=enrichment_db)
        assert llm.call_count == 1

    with get_connection(path=enrichment_db) as conn:
        case = conn.execute(
            "SELECT context_summary, embedding, is_published FROM cases "
            "WHERE id='PIX-TG-0001'"
        ).fetchone()
        assert case["context_summary"]
        assert case["embedding"] is None
        assert case["is_published"] == 1
        failure = conn.execute(
            "SELECT failure_class, failure_stage, attempts "
            "FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {
            "failure_class": "transient",
            "failure_stage": "embedding",
            "attempts": 1,
        }

    with patch("tools.enrich_cases._call_llm") as llm, patch(
        "tools.enrich_cases._call_embedding", return_value=b"recovered-vector"
    ) as embed_call:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()
        assert embed_call.call_count == 1

    with get_connection(path=enrichment_db) as conn:
        assert conn.execute(
            "SELECT embedding FROM cases WHERE id='PIX-TG-0001'"
        ).fetchone()[0] == b"recovered-vector"
        assert conn.execute(
            "SELECT COUNT(*) FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()[0] == 0


def test_missing_embedding_dead_letters_at_bounded_limit(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import (
        MAX_TRANSIENT_ENRICHMENT_ATTEMPTS,
        RetryableEnrichmentError,
        enrich_all,
    )

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ) as llm, patch(
        "tools.enrich_cases._call_embedding",
        side_effect=RetryableEnrichmentError("embedding unavailable"),
    ) as embed_call:
        for _ in range(MAX_TRANSIENT_ENRICHMENT_ATTEMPTS):
            enrich_all(db_path=enrichment_db)
        assert llm.call_count == 1
        assert embed_call.call_count == MAX_TRANSIENT_ENRICHMENT_ATTEMPTS

    with patch("tools.enrich_cases._call_llm") as llm, patch(
        "tools.enrich_cases._call_embedding"
    ) as embed_call:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()
        embed_call.assert_not_called()

    with get_connection(path=enrichment_db) as conn:
        failure = conn.execute(
            "SELECT failure_class, failure_stage, attempts, reason_code "
            "FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {
            "failure_class": "dead_letter",
            "failure_stage": "embedding",
            "attempts": MAX_TRANSIENT_ENRICHMENT_ATTEMPTS,
            "reason_code": "transient_retry_exhausted",
        }
        case = conn.execute(
            "SELECT context_summary, embedding, is_published FROM cases "
            "WHERE id='PIX-TG-0001'"
        ).fetchone()
        assert case["context_summary"]
        assert case["embedding"] is None
        assert case["is_published"] == 1


def test_embedding_retry_budget_resets_after_metadata_stage_recovers(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import RetryableEnrichmentError, enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm",
        side_effect=RetryableEnrichmentError("metadata unavailable"),
    ):
        enrich_all(db_path=enrichment_db)
        enrich_all(db_path=enrichment_db)

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ), patch(
        "tools.enrich_cases._call_embedding",
        side_effect=RetryableEnrichmentError("embedding unavailable"),
    ):
        enrich_all(db_path=enrichment_db)

    with get_connection(path=enrichment_db) as conn:
        failure = conn.execute(
            "SELECT failure_class, failure_stage, attempts FROM enrichment_quarantine "
            "WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {
            "failure_class": "transient",
            "failure_stage": "embedding",
            "attempts": 1,
        }
        case = conn.execute(
            "SELECT context_summary, embedding, is_published FROM cases "
            "WHERE id='PIX-TG-0001'"
        ).fetchone()
        assert case["context_summary"]
        assert case["embedding"] is None
        assert case["is_published"] == 1


def test_deterministic_embedding_failure_keeps_metadata_and_does_not_retry(
    enrichment_db,
):
    from app.db import get_connection
    from tools.enrich_cases import EmbeddingValidationError, enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ), patch(
        "tools.enrich_cases._call_embedding",
        side_effect=EmbeddingValidationError("malformed vector"),
    ):
        enrich_all(db_path=enrichment_db)

    with get_connection(path=enrichment_db) as conn:
        case = conn.execute(
            "SELECT context_summary, embedding, is_published FROM cases "
            "WHERE id='PIX-TG-0001'"
        ).fetchone()
        assert case["context_summary"]
        assert case["embedding"] is None
        assert case["is_published"] == 1
        failure = conn.execute(
            "SELECT failure_class, failure_stage, reason_code "
            "FROM enrichment_quarantine WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(failure) == {
            "failure_class": "deterministic",
            "failure_stage": "embedding",
            "reason_code": "embedding_processing_error",
        }

    with patch("tools.enrich_cases._call_llm") as llm, patch(
        "tools.enrich_cases._call_embedding"
    ) as embedding:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()
        embedding.assert_not_called()


def test_embedding_quarantine_reopens_only_for_relevant_model_change(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import EmbeddingValidationError, enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ), patch(
        "tools.enrich_cases._call_embedding",
        side_effect=EmbeddingValidationError("wrong embedding model"),
    ):
        enrich_all(db_path=enrichment_db)

    with patch("tools.enrich_cases._LLM_MODEL", "another-metadata-model"), patch(
        "tools.enrich_cases._call_llm"
    ) as llm, patch("tools.enrich_cases._call_embedding") as embedding:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()
        embedding.assert_not_called()

    with patch("tools.enrich_cases.EMBED_MODEL", "corrected-embedding-model"), patch(
        "tools.enrich_cases._call_llm"
    ) as llm, patch(
        "tools.enrich_cases._call_embedding", return_value=b"recovered-vector"
    ) as embedding:
        enrich_all(db_path=enrichment_db)
        llm.assert_not_called()
        embedding.assert_called_once()


def test_metadata_rebuild_removes_stale_similarity_edges(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import enrich_all

    with get_connection(path=enrichment_db) as conn:
        conn.execute(
            "UPDATE cases SET context_summary='done', embedding=? "
            "WHERE id='PIX-TG-0002'",
            (b"existing",),
        )
        conn.execute(
            "INSERT INTO case_similarities(case_id, related_id, score) "
            "VALUES ('PIX-TG-0001', 'PIX-TG-0002', 0.9)"
        )
        conn.commit()

    with patch(
        "tools.enrich_cases._call_llm", side_effect=_fake_llm_response
    ), patch("tools.enrich_cases._find_related", return_value=[]), patch(
        "tools.enrich_cases._call_embedding", return_value=b"vector"
    ):
        enrich_all(db_path=enrichment_db)

    with get_connection(path=enrichment_db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM case_similarities WHERE case_id='PIX-TG-0001'"
        ).fetchone()[0] == 0


def test_enrichment_failure_schema_migrates_existing_quarantine(enrichment_db):
    from app.db import get_connection
    from tools.enrich_cases import _ensure_quarantine_schema

    with get_connection(path=enrichment_db) as conn:
        conn.execute("DROP TABLE IF EXISTS enrichment_quarantine")
        conn.execute(
            """
            CREATE TABLE enrichment_quarantine (
                case_id TEXT PRIMARY KEY,
                source_fingerprint TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                quarantined_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "INSERT INTO enrichment_quarantine"
            "(case_id, source_fingerprint, reason_code) VALUES (?, ?, ?)",
            ("PIX-TG-0001", "fingerprint", "invalid_model_output"),
        )
        _ensure_quarantine_schema(conn)
        migrated = conn.execute(
            "SELECT failure_class, failure_stage, attempts FROM enrichment_quarantine "
            "WHERE case_id='PIX-TG-0001'"
        ).fetchone()
        assert dict(migrated) == {
            "failure_class": "deterministic",
            "failure_stage": "metadata",
            "attempts": 1,
        }


def test_call_llm_bounds_generation_options():
    envelope = {
        "done": True,
        "response": '{"context_summary":"ok","tags":[],"affects_versions":[],"fixed_in_version":null}'
    }
    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value=envelope,
    ) as post:
        from tools.enrich_cases import _call_llm

        assert _call_llm(
            {"title": "t", "problem": "p", "solution": "s", "version_notes": ""}
        ) is not None
    request = post.call_args.kwargs["json_payload"]
    assert request["format"] == "json"
    assert request["options"]["num_predict"] == 1024


def test_cli_parser_defaults_to_private_intake_database_and_configured_endpoint():
    from tools.enrich_cases import (
        DEFAULT_INTAKE_DB_PATH,
        DEFAULT_OLLAMA_URL,
        _build_parser,
    )

    args = _build_parser().parse_args([])
    assert args.db == DEFAULT_INTAKE_DB_PATH
    assert args.ollama_url == DEFAULT_OLLAMA_URL


def test_cli_forwards_explicit_database_and_normalized_ollama_url(enrichment_db):
    from tools.enrich_cases import main

    with patch("tools.enrich_cases.enrich_all") as enrich:
        main(
            [
                "--db",
                str(enrichment_db),
                "--ollama-url",
                "http://127.0.0.1:11434/",
            ]
        )

    enrich.assert_called_once_with(
        ollama_url="http://127.0.0.1:11434",
        db_path=enrichment_db.resolve(),
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "file:///private/cases",
        "http://127.0.0.1:11434?route=wrong",
        "http://127.0.0.1:11434#fragment",
        "http://127.0.0.1:11434?",
        "http://127.0.0.1:11434/path#",
    ],
)
def test_cli_rejects_invalid_model_endpoint_before_enrichment(endpoint):
    from tools.enrich_cases import main

    with patch("tools.enrich_cases.enrich_all") as enrich, pytest.raises(SystemExit):
        main(["--ollama-url", endpoint])

    enrich.assert_not_called()


def test_cli_endpoint_error_is_generic_and_does_not_echo_value(capsys):
    from tools.enrich_cases import main

    endpoint = "https://operator:" + "not-a-real-value" + "@model.invalid"
    with pytest.raises(SystemExit):
        main(["--ollama-url", endpoint])

    error = capsys.readouterr().err
    assert "valid bare HTTP(S) Ollama origin" in error
    assert endpoint not in error


def test_cli_recipient_denial_precedes_database_validation(monkeypatch, capsys):
    from tools.enrich_cases import main

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch(
        "tools.enrich_cases._validate_prepared_db",
        side_effect=AssertionError("database validation attempted"),
    ) as validate_db, patch("tools.enrich_cases.enrich_all") as enrich, pytest.raises(
        SystemExit
    ) as exit_info:
        main(["--db", "private.db", "--ollama-url", "http://127.0.0.1:11434"])

    assert exit_info.value.code == 2
    validate_db.assert_not_called()
    enrich.assert_not_called()
    error = capsys.readouterr().err
    assert "Private model recipient is not approved" in error
    assert "127.0.0.1" not in error


@pytest.mark.parametrize("existing_empty", [False, True])
def test_cli_rejects_unprepared_database_without_creating_it(
    tmp_path, existing_empty, capsys
):
    from tools.enrich_cases import main

    db_path = tmp_path / "not-prepared.db"
    if existing_empty:
        db_path.touch()
    with patch("tools.enrich_cases.enrich_all") as enrich, pytest.raises(SystemExit):
        main(["--db", str(db_path)])

    enrich.assert_not_called()
    assert db_path.exists() is existing_empty
    assert "existing prepared private intake database" in capsys.readouterr().err


def test_call_embedding_returns_valid_float32_blob(monkeypatch):
    from tools.enrich_cases import _call_embedding

    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value={"embedding": [0.25] * 768},
    ) as post:
        result = _call_embedding("text")
    assert isinstance(result, bytes)
    assert len(result) == 768 * 4
    assert post.call_args.kwargs["max_response_bytes"] == 64 * 1024
    assert post.call_args.kwargs["json_payload"]["prompt"] == "text"


@pytest.mark.parametrize("endpoint", _INVALID_OLLAMA_ORIGINS)
def test_call_embedding_rejects_invalid_origin_before_transport(endpoint):
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    with patch("tools.enrich_cases.post_json_bounded") as post:
        with pytest.raises(EmbeddingValidationError) as error:
            _call_embedding("private case text", ollama_url=endpoint)

    post.assert_not_called()
    assert str(error.value) == "embedding request configuration is invalid"
    assert error.value.__cause__ is None
    assert endpoint not in str(error.value)


def test_call_embedding_requires_ack_for_plaintext_loopback(monkeypatch):
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("tools.enrich_cases.post_json_bounded") as post:
        with pytest.raises(EmbeddingValidationError):
            _call_embedding("private case text")
    post.assert_not_called()


def test_call_embedding_rejects_remote_plaintext_even_with_ack():
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    with patch("tools.enrich_cases.post_json_bounded") as post:
        with pytest.raises(EmbeddingValidationError):
            _call_embedding(
                "private case text",
                ollama_url="http://model.internal:11434",
            )
    post.assert_not_called()


def test_call_embedding_allows_https_without_loopback_ack(monkeypatch):
    from tools.enrich_cases import _call_embedding

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch(
        "tools.enrich_cases.post_json_bounded",
        return_value={"embedding": [0.25] * 768},
    ) as post:
        assert isinstance(
            _call_embedding(
                "private case text",
                ollama_url="https://model.internal:11434",
            ),
            bytes,
        )
    post.assert_called_once()


@pytest.mark.parametrize(
    "error_type",
    ["BoundedHTTPResponseTooLarge", "BoundedHTTPResponseInvalid"],
)
def test_call_embedding_maps_bounded_response_failure_to_validation(error_type):
    import app.httpx_transport as transport
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    with patch(
        "tools.enrich_cases.post_json_bounded",
        side_effect=getattr(transport, error_type)(),
    ):
        with pytest.raises(EmbeddingValidationError) as error:
            _call_embedding("private case text")
    assert "private case text" not in str(error.value)


@pytest.mark.parametrize("endpoint", _INVALID_OLLAMA_ORIGINS)
def test_enrich_all_rejects_invalid_origin_before_database_or_transport(endpoint):
    from app.llm.ollama_client import OllamaConfigurationError
    from tools.enrich_cases import enrich_all

    with patch("tools.enrich_cases.get_connection") as get_connection, patch(
        "tools.enrich_cases.post_json_bounded"
    ) as post, pytest.raises(OllamaConfigurationError) as error:
        enrich_all(ollama_url=endpoint)

    get_connection.assert_not_called()
    post.assert_not_called()
    assert error.value.__cause__ is None
    assert endpoint not in str(error.value)


def test_enrich_all_recipient_denial_precedes_db_open_and_quarantine(monkeypatch):
    from app.llm.ollama_client import PrivateModelRecipientError
    from tools.enrich_cases import enrich_all

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("tools.enrich_cases.get_connection") as get_connection, patch(
        "tools.enrich_cases._quarantine"
    ) as quarantine, patch(
        "tools.enrich_cases.post_json_bounded"
    ) as post, pytest.raises(PrivateModelRecipientError):
        enrich_all(ollama_url="http://127.0.0.1:11434")

    get_connection.assert_not_called()
    quarantine.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_call_embedding_marks_retryable_http_status(status_code):
    from tools.enrich_cases import RetryableEnrichmentError, _call_embedding

    request = httpx.Request("POST", "http://localhost:11434/api/embeddings")
    response = httpx.Response(status_code, request=request)
    with patch("tools.enrich_cases.post_json_bounded", side_effect=httpx.HTTPStatusError(
        "status", request=request, response=response
    )):
        with pytest.raises(RetryableEnrichmentError):
            _call_embedding("text")


@pytest.mark.parametrize("status_code", [400, 501])
def test_call_embedding_quarantines_nonretryable_http_status(status_code):
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    request = httpx.Request("POST", "http://localhost:11434/api/embeddings")
    response = httpx.Response(status_code, request=request)
    with patch("tools.enrich_cases.post_json_bounded", side_effect=httpx.HTTPStatusError(
        "status", request=request, response=response
    )):
        with pytest.raises(EmbeddingValidationError):
            _call_embedding("text")


def test_call_embedding_separates_remote_and_local_protocol_errors():
    from tools.enrich_cases import (
        EmbeddingValidationError,
        RetryableEnrichmentError,
        _call_embedding,
    )

    request = httpx.Request("POST", "http://localhost:11434/api/embeddings")
    for remote_error in (
        httpx.RemoteProtocolError("truncated", request=request),
        httpx.ProxyError("proxy unavailable", request=request),
    ):
        with patch(
            "tools.enrich_cases.post_json_bounded", side_effect=remote_error
        ):
            with pytest.raises(RetryableEnrichmentError):
                _call_embedding("text")
    with patch(
        "tools.enrich_cases.post_json_bounded",
        side_effect=httpx.LocalProtocolError("invalid local request"),
    ):
        with pytest.raises(EmbeddingValidationError):
            _call_embedding("text")


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"embedding": [0.1]},
        {"embedding": ["bad"] * 768},
        {"embedding": [float("nan")] * 768},
        {"embedding": [1e308] + [0.0] * 767},
    ],
)
def test_call_embedding_rejects_malformed_vector(payload):
    from tools.enrich_cases import EmbeddingValidationError, _call_embedding

    with patch("tools.enrich_cases.post_json_bounded", return_value=payload):
        with pytest.raises(EmbeddingValidationError):
            _call_embedding("text")
