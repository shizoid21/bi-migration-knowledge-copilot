import io
import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)

_PING_OK = {"reachable": True, "model": "qwen3:14b", "model_available": True,
            "url": "loopback Ollama endpoint"}
_PING_FAIL = {"reachable": False, "url": "loopback Ollama endpoint", "model": "qwen3:14b"}
_PING_MODEL_MISSING = {"reachable": True, "model": "qwen3:14b", "model_available": False,
                       "url": "loopback Ollama endpoint"}


def _hit(n: int = 1) -> dict:
    return {
        "id": f"DEMO-CASE-{n:03d}",
        "title": f"Проверенный кейс {n}",
        "confidence": "confirmed",
        "score": 1.0,
        "match_reason": ["test fixture"],
        "source_type": "community_case",
        "source_category": "synthetic_demo",
        "ref": f"sample://DEMO-CASE-{n:03d}",
        "context_summary": "",
        "related": [],
        "_item": {
            "extra": {
                "sections": {
                    "solution": "Использовать проверенное детерминированное решение.",
                    "verification checklist": "Сверить результат с контрольным запросом.",
                },
                "example": "",
            },
            "_title_stems": set(),
        },
    }


_HITS = [_hit(n) for n in range(1, 5)]
_VALID_LLM = (
    "## Ответ\n"
    "Проверить решение по извлечённому кейсу (DEMO-CASE-001).\n\n"
    "## Уверенность\n"
    "likely — ответ ограничен синтетическим кейсом.\n\n"
    "## Что проверить\n"
    "- Сверить результат с контрольным запросом."
)


@pytest.fixture(autouse=True)
def synthetic_public_database(monkeypatch):
    """These endpoint tests mock retrieval; isolate them from process DB state."""
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")
    with patch("app.main._database_is_synthetic", return_value=True):
        yield


def _sse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    current = "message"
    for line in body.splitlines():
        if line.startswith("event: "):
            current = line[7:].strip()
        elif line.startswith("data: "):
            events.append((current, json.loads(line[6:])))
    return events


def test_stream_returns_sse_content_type_when_ollama_up():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM])):
        r = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})
    assert r.status_code == 200
    assert "text/event-stream" in r.headers["content-type"]


def test_stream_returns_json_fallback_when_ollama_down():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_FAIL):
        r = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})
    assert r.status_code == 200
    a = r.json()
    assert a["mode"] == "deterministic_fallback"


def test_stream_body_contains_meta_token_done_events():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM[:40], _VALID_LLM[40:]])):
        r = client.post("/api/ask_llm_stream", json={"question": "что такое PIX Meta?"})
    body = r.text
    assert "event: meta" in body
    assert "event: token" in body
    assert "event: done" in body


def test_stream_meta_event_has_required_keys():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM])):
        r = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})
    events = {}
    current = "message"
    for line in r.text.split("\n"):
        if line.startswith("event: "):
            current = line[7:].strip()
        elif line.startswith("data: "):
            try:
                events[current] = json.loads(line[6:])
            except Exception:
                pass
    meta = events.get("meta", {})
    for key in (
        "sources", "confidence", "confidence_marker", "version_notes", "risks",
        "clarify", "qa_checklist", "used_user_context", "intent",
        "retrieval_rationale", "mode", "llm_model", "warnings",
    ):
        assert key in meta, f"meta event missing required key: {key}"
    assert meta["mode"] == "llm"
    assert meta["confidence"] == "likely"
    assert meta["confidence_marker"] == "🔶"
    assert meta["risks"]
    assert meta["clarify"]
    assert meta["qa_checklist"]
    assert "experts" not in meta


def test_stream_passes_think_false_by_default():
    captured = {}

    def fake_stream(messages, timeout=180, think=None):
        captured["think"] = think
        return iter([_VALID_LLM])

    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", side_effect=fake_stream):
        client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})
    assert captured["think"] is False


def test_stream_passes_think_true_when_deep():
    captured = {}

    def fake_stream(messages, timeout=180, think=None):
        captured["think"] = think
        return iter([_VALID_LLM])

    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", side_effect=fake_stream):
        client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?", "deep": True})
    assert captured["think"] is True


def test_stream_token_events_carry_text():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM])):
        r = client.post("/api/ask_llm_stream", json={"question": "вопрос про BI-фильтр"})
    token_texts = []
    current = "message"
    for line in r.text.split("\n"):
        if line.startswith("event: "):
            current = line[7:].strip()
        elif line.startswith("data: ") and current == "token":
            try:
                token_texts.append(json.loads(line[6:]).get("text", ""))
            except Exception:
                pass
    assert any("Ответ" in t or "тест" in t for t in token_texts)


def test_empty_retrieval_never_calls_ollama_and_both_endpoints_match():
    with patch("app.main.retriever.search", return_value=[]), \
         patch("app.main.oll.ping") as ping, \
         patch("app.main.oll.chat") as chat, \
         patch("app.main.oll.chat_stream") as chat_stream:
        regular = client.post("/api/ask_llm", json={"question": "совсем неизвестная тема"})
        streaming = client.post("/api/ask_llm_stream", json={"question": "совсем неизвестная тема"})

    ping.assert_not_called()
    chat.assert_not_called()
    chat_stream.assert_not_called()
    assert "application/json" in streaming.headers["content-type"]

    regular_body = regular.json()
    streaming_body = streaming.json()
    comparable = (
        "answer", "sources", "confidence", "confidence_marker", "warnings",
        "intent", "retrieval_rationale", "mode",
    )
    assert {key: regular_body.get(key) for key in comparable} == {
        key: streaming_body.get(key) for key in comparable
    }
    assert regular_body["mode"] == "deterministic_fallback"
    assert regular_body["sources"] == []
    assert "Нет источников" in " ".join(regular_body["warnings"])
    assert regular_body["retrieval_rationale"]
    assert "experts" not in regular_body


def test_reachable_ollama_without_requested_model_falls_back_consistently():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_MODEL_MISSING), \
         patch("app.main.oll.chat") as chat, \
         patch("app.main.oll.chat_stream") as chat_stream:
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})

    chat.assert_not_called()
    chat_stream.assert_not_called()
    assert regular.json()["mode"] == "deterministic_fallback"
    assert streaming.json()["mode"] == "deterministic_fallback"
    assert regular.json()["warnings"] == streaming.json()["warnings"]
    assert "не найдена" in " ".join(regular.json()["warnings"])


def test_untrusted_plaintext_recipient_blocks_both_paths_before_ping(monkeypatch):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.OLLAMA_URL", "http://model.example:11434"), \
         patch("app.main.oll.ping") as ping, \
         patch("app.main.oll.chat") as chat, \
         patch("app.main.oll.chat_stream") as chat_stream:
        regular = client.post(
            "/api/ask_llm", json={"question": "как проверить BI-фильтр?"}
        )
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    ping.assert_not_called()
    chat.assert_not_called()
    chat_stream.assert_not_called()
    for response in (regular, streaming):
        body = response.json()
        assert body["mode"] == "deterministic_fallback"
        warning = " ".join(body["warnings"])
        assert "политикой получателя" in warning
        assert "model.example" not in response.text


def test_certificate_validated_https_recipient_reaches_generation(monkeypatch):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.OLLAMA_URL", "https://model.example"), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value=_VALID_LLM), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM])):
        regular = client.post(
            "/api/ask_llm", json={"question": "как проверить BI-фильтр?"}
        )
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    assert regular.json()["mode"] == "llm"
    assert any(name == "token" for name, _ in _sse_events(streaming.text))


def test_stream_failure_never_releases_unvalidated_partial_text():
    secret_detail = "stream interrupted at https://" + "user" + ":" + (
        "secret@internal.invalid/private"
    )

    def failing_stream(*args, **kwargs):
        yield "частичный ответ"
        raise RuntimeError(secret_detail)

    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat_stream", side_effect=failing_stream):
        response = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})

    events = _sse_events(response.text)
    assert [name for name, _ in events] == ["meta", "fallback", "done"]
    fallback = next(payload for name, payload in events if name == "fallback")
    assert fallback["mode"] == "deterministic_fallback"
    assert fallback["replace_partial"] is False
    assert fallback["answer"] == "Использовать проверенное детерминированное решение."
    assert fallback["sources"]
    assert fallback["intent"]
    assert fallback["retrieval_rationale"]
    warnings = " ".join(fallback["warnings"])
    assert "RuntimeError" in warnings
    assert secret_detail not in warnings
    assert "user:secret" not in response.text
    assert "experts" not in fallback


@pytest.mark.parametrize(
    "protocol_tail",
    [
        b"{not-json}\n" + json.dumps({
            "message": {"content": ""},
            "done": True,
        }).encode() + b"\n",
        b"",
        b'{"message":{"content":""},"done":false,"done":true}\n',
    ],
    ids=["malformed-record", "eof-before-terminal", "ambiguous-terminal"],
)
def test_real_stream_protocol_failure_falls_back_without_partial_token(
    protocol_tail,
):
    buffered_marker = "PROTOCOL-PARTIAL-MARKER"
    generated = _VALID_LLM + "\n" + buffered_marker
    first_record = json.dumps({
        "message": {"content": generated},
        "done": False,
    }, ensure_ascii=False).encode("utf-8") + b"\n"

    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch(
             "app.llm.ollama_client._urlopen",
             return_value=io.BytesIO(first_record + protocol_tail),
         ):
        response = client.post(
            "/api/ask_llm_stream",
            json={"question": "как проверить BI-фильтр?"},
        )

    events = _sse_events(response.text)
    assert [name for name, _ in events] == ["meta", "fallback", "done"]
    assert not any(name == "token" for name, _ in events)
    fallback = next(payload for name, payload in events if name == "fallback")
    assert fallback["mode"] == "deterministic_fallback"
    assert fallback["replace_partial"] is False
    assert "OllamaProtocolError" in " ".join(fallback["warnings"])
    assert buffered_marker not in response.text


def test_real_non_stream_incomplete_envelope_uses_safe_fallback():
    buffered_marker = "NONSTREAM-INCOMPLETE-MARKER"
    generated = _VALID_LLM + "\n" + buffered_marker
    response_body = json.dumps({
        "message": {"content": generated},
        "done": False,
    }, ensure_ascii=False).encode("utf-8")

    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch(
             "app.llm.ollama_client._urlopen",
             return_value=io.BytesIO(response_body),
         ):
        response = client.post(
            "/api/ask_llm",
            json={"question": "как проверить BI-фильтр?"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "deterministic_fallback"
    assert "OllamaProtocolError" in " ".join(body["warnings"])
    assert buffered_marker not in response.text


def test_non_stream_llm_failure_does_not_return_exception_details():
    secret_detail = "failed at https://" + "user" + ":" + (
        "secret@internal.invalid/private?token=hidden"
    )
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", side_effect=RuntimeError(secret_detail)):
        response = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "deterministic_fallback"
    warnings = " ".join(body["warnings"])
    assert "RuntimeError" in warnings
    assert secret_detail not in warnings
    assert "user:secret" not in response.text


def test_empty_llm_output_uses_fallback_in_json_and_sse():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value="<think>только рассуждение</think>"), \
         patch("app.main.oll.chat_stream", return_value=iter([])):
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post("/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"})

    assert regular.json()["mode"] == "deterministic_fallback"
    events = _sse_events(streaming.text)
    fallback = next(payload for name, payload in events if name == "fallback")
    assert fallback["mode"] == "deterministic_fallback"
    assert fallback["replace_partial"] is False
    assert regular.json()["answer"] == fallback["answer"]
    assert "не вернула текст" in " ".join(fallback["warnings"])


@pytest.mark.parametrize(
    "invalid_text",
    [
        "У PIX точно есть волшебная настройка (DEMO-CASE-001).",
        (
            "## Ответ\nВыдуманная функция (FAKE-999).\n\n"
            "## Уверенность\nhigh — точно.\n\n"
            "## Что проверить\n—"
        ),
        (
            "## Ответ\nНет ссылки на кейс.\n\n"
            "## Уверенность\nmedium — возможно.\n\n"
            "## Что проверить\n—"
        ),
    ],
)
def test_unvalidated_llm_output_falls_back_in_json_and_sse(invalid_text):
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value=invalid_text), \
         patch("app.main.oll.chat_stream", return_value=iter([invalid_text])):
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    assert regular.json()["mode"] == "deterministic_fallback"
    events = _sse_events(streaming.text)
    assert not any(name == "token" for name, _ in events)
    fallback = next(payload for name, payload in events if name == "fallback")
    assert fallback["mode"] == "deterministic_fallback"
    assert fallback["replace_partial"] is False
    assert "Показан детерминированный ответ" in " ".join(fallback["warnings"])


def test_valid_grounded_llm_output_is_accepted_in_json_and_sse():
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value=_VALID_LLM), \
         patch("app.main.oll.chat_stream", return_value=iter([_VALID_LLM])):
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    assert regular.json()["mode"] == "llm"
    events = _sse_events(streaming.text)
    token = next(payload for name, payload in events if name == "token")
    assert token["text"] == _VALID_LLM


def test_llm_cannot_cite_retrieved_but_unexposed_source():
    hidden_source_answer = _VALID_LLM.replace("DEMO-CASE-001", "DEMO-CASE-004")
    with patch("app.main.retriever.search", return_value=_HITS), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value=hidden_source_answer), \
         patch("app.main.oll.chat_stream", return_value=iter([hidden_source_answer])):
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    assert regular.json()["mode"] == "deterministic_fallback"
    events = _sse_events(streaming.text)
    assert not any(name == "token" for name, _ in events)
    assert any(name == "fallback" for name, _ in events)


def test_llm_confidence_cannot_exceed_unverified_evidence():
    unverified_hits = [{**hit, "confidence": "unverified"} for hit in _HITS]
    overconfident = _VALID_LLM.replace("likely —", "likely —")
    # The structured evidence is unverified, so even a syntactically valid
    # `likely` claim must fail closed.
    with patch("app.main.retriever.search", return_value=unverified_hits), \
         patch("app.main.oll.ping", return_value=_PING_OK), \
         patch("app.main.oll.chat", return_value=overconfident), \
         patch("app.main.oll.chat_stream", return_value=iter([overconfident])):
        regular = client.post("/api/ask_llm", json={"question": "как проверить BI-фильтр?"})
        streaming = client.post(
            "/api/ask_llm_stream", json={"question": "как проверить BI-фильтр?"}
        )

    assert regular.json()["mode"] == "deterministic_fallback"
    events = _sse_events(streaming.text)
    assert not any(name == "token" for name, _ in events)
    assert any(name == "fallback" for name, _ in events)
