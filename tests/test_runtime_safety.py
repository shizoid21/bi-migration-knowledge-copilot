from __future__ import annotations

import json
import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
import httpx
from fastapi.testclient import TestClient

_PRIVATE_TOKEN = "test-" + ("x" * 32)


async def _request_from_peer(
    app,
    path: str,
    *,
    peer: str = "127.0.0.1",
    base_url: str = "http://127.0.0.1:8000",
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
):
    transport = httpx.ASGITransport(app=app, client=(peer, 4567))
    async with httpx.AsyncClient(
        transport=transport,
        base_url=base_url,
        headers=headers,
    ) as client:
        return await client.get(path)


def _insert_case(db_path: Path, *, synthetic: bool) -> None:
    from app.db import get_connection, init_db
    from tools.migrate_json_to_db import insert_case

    init_db(path=db_path)
    conn = get_connection(path=db_path)
    try:
        insert_case(conn, {
            "id": "DEMO" if synthetic else "PRIVATE",
            "title": "test record",
            "source_type": "synthetic_case" if synthetic else "community_case",
            "source_category": "synthetic_demo" if synthetic else "private_intake",
            "confidence": "likely" if synthetic else "confirmed",
            "source_url": "" if synthetic else "https://private.invalid/message/1",
            "ref": "sample://DEMO" if synthetic else "private://message/1",
            "extra": {
                "synthetic": synthetic,
                **(
                    {
                        "evidence_level": "illustrative",
                        "review_status": "synthetic_tested",
                    }
                    if synthetic
                    else {}
                ),
            },
        })
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def runtime_client(tmp_path, monkeypatch):
    import app.db as db_module
    import app.main as main_module

    db_path = tmp_path / "runtime.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    monkeypatch.delenv("KB_ALLOW_NON_SYNTHETIC", raising=False)
    monkeypatch.delenv("KB_PRIVATE_ACCESS_TOKEN", raising=False)
    from app.db import init_db
    init_db(path=db_path)
    with TestClient(main_module.app) as client:
        yield client, db_path


def test_public_runtime_refuses_non_synthetic_database(runtime_client):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=False)

    response = client.get("/api/kb/case/PRIVATE")

    assert response.status_code == 503
    assert response.json()["error"] == "non_synthetic_database"
    assert "PRIVATE" not in response.text
    assert "private.invalid" not in response.text


def test_explicit_escape_allows_trusted_non_synthetic_database(runtime_client, monkeypatch):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)

    response = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers={"X-KB-Private-Token": _PRIVATE_TOKEN},
        )
    )

    assert response.status_code == 200
    assert response.json()["id"] == "PRIVATE"


def test_private_access_token_fails_closed(monkeypatch):
    from app.main import _private_access_token_matches

    monkeypatch.delenv("KB_PRIVATE_ACCESS_TOKEN", raising=False)
    assert _private_access_token_matches(_PRIVATE_TOKEN) is False
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", "too-short")
    assert _private_access_token_matches("too-short") is False
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    assert _private_access_token_matches("wrong-" + ("y" * 32)) is False
    assert _private_access_token_matches(_PRIVATE_TOKEN) is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("localhost", ("localhost", None)),
        ("LOCALHOST:8000", ("localhost", 8000)),
        ("127.0.0.1:8000", ("127.0.0.1", 8000)),
        ("[::1]:8000", ("::1", 8000)),
        ("127.0.0.1.attacker", ("127.0.0.1.attacker", None)),
        ("user@localhost:8000", None),
        ("localhost:65536", None),
        (" localhost:8000", None),
    ],
)
def test_authority_parser_is_literal_and_bounded(value, expected):
    from app.main import _parse_authority

    assert _parse_authority(value) == expected


def test_remote_request_is_denied_even_with_non_synthetic_escape(
    runtime_client, monkeypatch
):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)

    async def request_from_remote_peer():
        transport = httpx.ASGITransport(
            app=main_module.app,
            client=("203.0.113.10", 4567),
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:8000",
            headers={"X-KB-Private-Token": _PRIVATE_TOKEN},
        ) as client:
            return await client.get("/api/kb/case/PRIVATE")

    response = asyncio.run(request_from_remote_peer())
    assert response.status_code == 503
    assert response.json()["error"] == "non_synthetic_database"
    assert "explicit local authorization" in response.json()["detail"]


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example:8000",
        "127.0.0.1.attacker.example:8000",
        "2130706433:8000",
        "0x7f000001:8000",
        "127.1:8000",
        "user@127.0.0.1:8000",
        "127.0.0.1:0",
    ],
)
def test_private_escape_rejects_nonliteral_or_malformed_host(
    runtime_client, monkeypatch, host
):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    response = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers={"Host": host, "X-KB-Private-Token": _PRIVATE_TOKEN},
        )
    )
    assert response.status_code == 503
    assert response.json()["error"] == "non_synthetic_database"


@pytest.mark.parametrize(
    "origin",
    [
        "http://attacker.example:8000",
        "null",
        "http://127.0.0.1:8001",
        "https://127.0.0.1:8000",
        "http://user@127.0.0.1:8000",
        "http://127.0.0.1:8000/path",
    ],
)
def test_private_escape_rejects_mismatched_or_malformed_origin(
    runtime_client, monkeypatch, origin
):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    response = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers={
                "Origin": origin,
                "X-KB-Private-Token": _PRIVATE_TOKEN,
            },
        )
    )
    assert response.status_code == 503


def test_private_escape_rejects_duplicate_host(runtime_client, monkeypatch):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    response = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers=[
                ("Host", "127.0.0.1:8000"),
                ("Host", "attacker.example:8000"),
                ("X-KB-Private-Token", _PRIVATE_TOKEN),
            ],
        )
    )
    assert response.status_code == 503


def test_private_escape_accepts_matching_loopback_origin(runtime_client, monkeypatch):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    response = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers={
                "Origin": "http://127.0.0.1:8000",
                "X-KB-Private-Token": _PRIVATE_TOKEN,
            },
        )
    )
    assert response.status_code == 200


def test_private_escape_rejects_missing_or_wrong_capability(runtime_client, monkeypatch):
    _, db_path = runtime_client
    import app.main as main_module

    _insert_case(db_path, synthetic=False)
    monkeypatch.setenv("KB_ALLOW_NON_SYNTHETIC", "true")
    monkeypatch.setenv("KB_PRIVATE_ACCESS_TOKEN", _PRIVATE_TOKEN)
    missing = asyncio.run(
        _request_from_peer(main_module.app, "/api/kb/case/PRIVATE")
    )
    wrong = asyncio.run(
        _request_from_peer(
            main_module.app,
            "/api/kb/case/PRIVATE",
            headers={
                "X-KB-Private-Token": "wrong-" + ("y" * 32),
            },
        )
    )
    assert missing.status_code == 503
    assert wrong.status_code == 503


def test_synthetic_demo_preserves_existing_host_compatibility(runtime_client):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=True)

    response = client.get(
        "/api/kb/case/DEMO",
        headers={"Host": "portfolio-demo.example", "Origin": "https://portfolio-demo.example"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "DEMO"


def test_sample_builder_output_is_accepted_by_public_guard(tmp_path, monkeypatch):
    import app.db as db_module
    import app.main as main_module
    from tools.build_sample_db import build_database

    db_path = tmp_path / "demo_kb.db"
    build_database(output=db_path)
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    monkeypatch.delenv("KB_ALLOW_NON_SYNTHETIC", raising=False)

    with TestClient(main_module.app) as client:
        response = client.get("/api/kb/meta")

    assert response.status_code == 200
    assert response.json()["synthetic_demo"] is True
    assert "models" not in response.json()["llm"]


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("source_type", "community_case"),
        ("confidence", "confirmed"),
        ("source_url", " "),
        ("ref", "private://DEMO"),
    ],
)
def test_public_runtime_rejects_incomplete_synthetic_row_markers(
    runtime_client, column, value
):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=True)
    import app.db as db_module

    conn = db_module.get_connection(path=db_path)
    try:
        conn.execute(f"UPDATE cases SET {column}=? WHERE id='DEMO'", (value,))
        conn.commit()
    finally:
        conn.close()

    response = client.get("/api/kb/case/DEMO")
    assert response.status_code == 503
    assert response.json()["error"] == "non_synthetic_database"


@pytest.mark.parametrize(
    ("extra_field", "value"),
    [
        ("synthetic", False),
        ("evidence_level", "verified"),
        ("review_status", "approved"),
    ],
)
def test_public_runtime_rejects_incomplete_synthetic_extra_markers(
    runtime_client, extra_field, value
):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=True)
    import app.db as db_module

    conn = db_module.get_connection(path=db_path)
    try:
        row = conn.execute("SELECT extra FROM cases WHERE id='DEMO'").fetchone()
        extra = json.loads(row["extra"])
        extra[extra_field] = value
        conn.execute(
            "UPDATE cases SET extra=? WHERE id='DEMO'",
            (json.dumps(extra),),
        )
        conn.commit()
    finally:
        conn.close()

    response = client.get("/api/kb/case/DEMO")
    assert response.status_code == 503
    assert response.json()["error"] == "non_synthetic_database"


async def _raw_post(app, *, headers, chunks):
    messages = [
        {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(chunks) - 1,
        }
        for index, chunk in enumerate(chunks)
    ]
    sent = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/search",
        "raw_path": b"/api/search",
        "query_string": b"",
        "root_path": "",
        "headers": [(name.lower(), value) for name, value in headers],
        "client": ("127.0.0.1", 4567),
        "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    return start


async def _raw_get_without_body_completion(app):
    sent = []

    async def receive():
        raise AssertionError("body limiter must not wait for a GET request body")

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/health",
        "raw_path": b"/api/health",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8000")],
        "client": ("127.0.0.1", 4567),
        "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    return next(message for message in sent if message["type"] == "http.response.start")


@pytest.mark.parametrize(
    "declared_length",
    [
        lambda limit: str(limit + 1).encode(),
        lambda _limit: b"9" * 100,
    ],
)
def test_declared_oversized_body_is_rejected_before_parsing(
    runtime_client, declared_length
):
    _, _db_path = runtime_client
    import app.main as main_module

    start = asyncio.run(
        _raw_post(
            main_module.app,
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", b"application/json"),
                (
                    b"content-length",
                    declared_length(main_module._MAX_REQUEST_BODY_BYTES),
                ),
            ],
            chunks=[b"{}"],
        )
    )
    headers = dict(start["headers"])
    assert start["status"] == 413
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert b"default-src 'self'" in headers[b"content-security-policy"]


def test_streamed_oversized_body_without_length_is_rejected(runtime_client):
    _, _db_path = runtime_client
    import app.main as main_module

    limit = main_module._MAX_REQUEST_BODY_BYTES
    start = asyncio.run(
        _raw_post(
            main_module.app,
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", b"application/json"),
            ],
            chunks=[b"x" * limit, b"y"],
        )
    )
    headers = dict(start["headers"])
    assert start["status"] == 413
    assert headers[b"x-frame-options"] == b"DENY"


def test_oversized_message_never_reaches_downstream_parser():
    import app.main as main_module

    delivered = []
    sent = []
    messages = [
        {"type": "http.request", "body": b"1234", "more_body": True},
        {"type": "http.request", "body": b"5", "more_body": False},
    ]

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    async def parser_app(_scope, receive_body, send_response):
        while True:
            message = await receive_body()
            delivered.append(message["body"])
            if not message.get("more_body", False):
                break
        await send_response({"type": "http.response.start", "status": 204, "headers": []})
        await send_response({"type": "http.response.body", "body": b""})

    limiter = main_module.RawRequestBodyLimitMiddleware(
        parser_app,
        max_bytes=4,
        max_messages=4,
    )
    scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }
    asyncio.run(limiter(scope, receive, send))

    start = next(message for message in sent if message["type"] == "http.response.start")
    headers = dict(start["headers"])
    assert start["status"] == 413
    assert delivered == [b"1234"]
    assert headers[b"x-content-type-options"] == b"nosniff"


def test_zero_byte_continuations_are_message_bounded(runtime_client):
    _, _db_path = runtime_client
    import app.main as main_module

    chunks = [b""] * (main_module._MAX_REQUEST_BODY_MESSAGES + 1)
    start = asyncio.run(
        _raw_post(
            main_module.app,
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", b"application/json"),
            ],
            chunks=chunks,
        )
    )
    headers = dict(start["headers"])
    assert start["status"] == 413
    assert headers[b"x-content-type-options"] == b"nosniff"


def test_malformed_content_length_is_rejected_with_security_headers(runtime_client):
    _, _db_path = runtime_client
    import app.main as main_module

    for content_length_headers in (
        [(b"content-length", b"-1")],
        [(b"content-length", b"1"), (b"content-length", b"1")],
    ):
        start = asyncio.run(
            _raw_post(
                main_module.app,
                headers=[
                    (b"host", b"127.0.0.1:8000"),
                    (b"content-type", b"application/json"),
                    *content_length_headers,
                ],
                chunks=[b"{}"],
            )
        )
        headers = dict(start["headers"])
        assert start["status"] == 400
        assert headers[b"x-frame-options"] == b"DENY"


def test_body_limiter_does_not_wait_for_get_body(runtime_client):
    _, _db_path = runtime_client
    import app.main as main_module

    start = asyncio.run(_raw_get_without_body_completion(main_module.app))
    assert start["status"] == 200


def test_body_limiter_does_not_preread_unconsumed_post_body():
    import app.main as main_module

    sent = []

    async def receive():
        raise AssertionError("lazy limiter must not read an unconsumed request body")

    async def send(message):
        sent.append(message)

    async def bodyless_app(_scope, _receive, send_response):
        await send_response({"type": "http.response.start", "status": 204, "headers": []})
        await send_response({"type": "http.response.body", "body": b""})

    limiter = main_module.RawRequestBodyLimitMiddleware(
        bodyless_app,
        max_bytes=4,
        max_messages=4,
    )
    scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"content-length", b"1")],
    }
    asyncio.run(limiter(scope, receive, send))

    start = next(message for message in sent if message["type"] == "http.response.start")
    assert start["status"] == 204


def test_small_request_body_still_reaches_fastapi_validation(runtime_client):
    client, _ = runtime_client
    response = client.post(
        "/api/search",
        content=b"{}",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422


def test_request_body_at_limit_is_not_rejected(runtime_client):
    _, _db_path = runtime_client
    import app.main as main_module

    start = asyncio.run(
        _raw_post(
            main_module.app,
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", b"application/json"),
                (
                    b"content-length",
                    b"0" * 100 + str(main_module._MAX_REQUEST_BODY_BYTES).encode(),
                ),
            ],
            chunks=[b" " * main_module._MAX_REQUEST_BODY_BYTES],
        )
    )
    assert start["status"] == 422


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/search", {"question": " "}),
        ("/api/search", {"question": "x" * 2_001}),
        ("/api/search", {"question": "test", "max_hits": 0}),
        ("/api/search", {"question": "test", "max_hits": 11}),
        ("/api/ask", {"question": "test", "version": "v" * 65}),
        ("/api/ask", {"question": "test", "deep": "sometimes"}),
        ("/api/ask", {"question": "test", "mode": "private"}),
    ],
)
def test_api_rejects_unbounded_or_unknown_input(runtime_client, path, payload):
    client, _ = runtime_client
    response = client.post(path, json=payload)
    assert response.status_code == 422


def test_case_pagination_is_clamped(runtime_client):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=True)

    negative = client.get("/api/kb/cases?limit=-5&offset=-10")
    excessive = client.get("/api/kb/cases?limit=999999&offset=999999999")

    assert negative.status_code == 200
    assert negative.json()["returned"] == 1
    assert negative.json()["offset"] == 0
    assert excessive.status_code == 200
    assert excessive.json()["returned"] == 0
    assert excessive.json()["offset"] == 100_000


def test_security_headers_are_applied_to_html_and_api(runtime_client):
    client, _ = runtime_client
    for response in (client.get("/"), client.get("/api/health")):
        csp = response.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "unsafe-inline" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["permissions-policy"]


def test_remote_asset_api_docs_are_disabled_but_openapi_contract_is_available(
    runtime_client,
):
    client, _ = runtime_client
    assert client.get("/docs").status_code == 404
    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "BI Migration Knowledge Copilot"


def test_broken_fts_index_is_an_infrastructure_error_not_an_empty_answer(
    runtime_client,
):
    client, db_path = runtime_client
    _insert_case(db_path, synthetic=True)
    from app.db import get_connection

    conn = get_connection(path=db_path)
    try:
        conn.execute("DROP TABLE cases_fts")
        conn.commit()
    finally:
        conn.close()

    response = client.post(
        "/api/ask", json={"question": "Как проверить BI-фильтр?"}
    )
    assert response.status_code == 503
    assert response.json()["error"] == "retrieval_unavailable"
    assert "index" in response.json()["detail"]


def test_browser_escaping_covers_both_quote_characters():
    script = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    assert '.replace(/"/g,"&quot;")' in script
    assert ".replace(/'/g,\"&#39;\")" in script


def test_browser_queries_abort_previous_request_and_guard_stale_updates():
    script = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "new AbortController()" in script
    assert "activeAskSequence" in script
    assert "signal: request.controller.signal" in script
    assert script.count("isActiveAsk(request)") >= 5
    assert "clearAnswerState();" in script
    assert 'showAskError("Ошибка потока:' in script


def test_browser_case_modal_aborts_and_ignores_stale_detail_requests():
    script = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "activeModalController" in script
    assert "activeModalSequence" in script
    assert "signal: request.controller.signal" in script
    assert "request.sequence!==activeModalSequence" in script


def test_openapi_documents_rest_models_and_dual_stream_contract(runtime_client):
    client, _ = runtime_client
    document = client.get("/openapi.json").json()
    paths = document["paths"]

    for path in ("/api/health", "/api/kb/meta", "/api/kb/cases", "/api/kb/case/{case_id}"):
        operation = paths[path]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema not in ({}, None)

    stream_content = paths["/api/ask_llm_stream"]["post"]["responses"]["200"]["content"]
    assert "text/event-stream" in stream_content
    assert stream_content["text/event-stream"]["schema"]["type"] == "string"
    assert stream_content["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AnswerObject"
    }


def test_ui_does_not_promise_hidden_reasoning_accuracy_or_fixed_latency():
    web = Path(__file__).resolve().parents[1] / "web"
    copy = (web / "index.html").read_text(encoding="utf-8")
    copy += (web / "app.js").read_text(encoding="utf-8")
    lowered = copy.lower()
    assert "цепочка рассуждений" not in lowered
    assert "медленнее, точнее" not in lowered
    assert "~25-40" not in lowered
    assert "~5-10" not in lowered


def test_launchers_pin_builder_and_runtime_to_demo_database():
    root = Path(__file__).resolve().parents[1]
    for name in ("run_demo.bat", "run_demo.sh"):
        text = (root / name).read_text(encoding="utf-8")
        assert "demo_kb.db" in text
        assert "--output" in text
        assert "KB_DB_PATH" in text
        assert "--host 127.0.0.1 --port 8000" in text


def test_ollama_endpoint_scope_reports_remote_override():
    from app.llm.ollama_client import endpoint_scope

    assert endpoint_scope("http://127.0.0.1:11434") == "loopback"
    assert endpoint_scope("http://localhost:11434") == "loopback"
    assert endpoint_scope("https://trusted-ollama.example") == "configured"
