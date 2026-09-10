from __future__ import annotations

from unittest.mock import patch, sentinel

import httpx
import pytest

from app.httpx_transport import (
    BoundedHTTPResponseInvalid,
    BoundedHTTPResponseTooLarge,
    direct_httpx_options,
    post_json_bounded,
)


def test_direct_httpx_options_disable_environment_transport_by_default(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    options = direct_httpx_options()

    assert options == {
        "trust_env": False,
        "verify": True,
        "follow_redirects": False,
    }


def test_direct_httpx_options_prefer_certificate_file(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "custom-ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "custom-ca-dir")

    with patch(
        "app.httpx_transport.ssl.create_default_context",
        return_value=sentinel.ssl_context,
    ) as create_context:
        options = direct_httpx_options()

    create_context.assert_called_once_with(cafile="custom-ca.pem")
    assert options == {
        "trust_env": False,
        "verify": sentinel.ssl_context,
        "follow_redirects": False,
    }


def test_direct_httpx_options_use_certificate_directory_as_fallback(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", "custom-ca-dir")

    with patch(
        "app.httpx_transport.ssl.create_default_context",
        return_value=sentinel.ssl_context,
    ) as create_context:
        options = direct_httpx_options()

    create_context.assert_called_once_with(capath="custom-ca-dir")
    assert options == {
        "trust_env": False,
        "verify": sentinel.ssl_context,
        "follow_redirects": False,
    }


class _ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.iterated = 0

    def __iter__(self):
        for chunk in self.chunks:
            self.iterated += 1
            yield chunk


def _mock_transport(handler):
    return patch(
        "app.httpx_transport.direct_httpx_options",
        return_value={
            "transport": httpx.MockTransport(handler),
            "trust_env": False,
        },
    )


def test_post_json_bounded_returns_json_after_complete_raw_read():
    body = (
        '{"model":"qwen3:14b","done":true,"response":"{}",'
        '"metrics":{"eval_count":1},"label":"тест 🚀"}'
    ).encode("utf-8")

    def handler(request):
        assert request.headers["accept-encoding"] == "identity"
        assert request.read() == b'{"question":"private"}'
        return httpx.Response(
            200,
            headers={"content-length": str(len(body))},
            stream=_ChunkStream([body]),
        )

    with _mock_transport(handler):
        result = post_json_bounded(
            "https://private-model.example/api/generate",
            json_payload={"question": "private"},
            timeout=3.0,
            max_response_bytes=128,
        )

    assert result == {
        "model": "qwen3:14b",
        "done": True,
        "response": "{}",
        "metrics": {"eval_count": 1},
        "label": "тест 🚀",
    }


@pytest.mark.parametrize(
    "body",
    [
        b'{"done":true,"done":false}',
        b'{"nested":{"value":1,"value":2}}',
        b'{"value":NaN}',
        b'{"value":Infinity}',
        b'{"value":-Infinity}',
        b'{"value":1e400}',
        b'{"value":"\xff"}',
        b'{"value":"\\ud800"}',
        (b"[" * 65) + b"0" + (b"]" * 65),
    ],
)
def test_post_json_bounded_rejects_ambiguous_or_unsafe_json(body):
    def handler(_request):
        return httpx.Response(200, stream=_ChunkStream([body]))

    with _mock_transport(handler), pytest.raises(
        BoundedHTTPResponseInvalid
    ) as error:
        post_json_bounded(
            "https://model.example/api/generate",
            json_payload={},
            timeout=3.0,
            max_response_bytes=4096,
        )

    assert str(error.value) == "Invalid model response envelope"
    assert error.value.__cause__ is None


def test_post_json_bounded_rejects_declared_oversize_before_body_iteration():
    stream = _ChunkStream([b'{"private":"must-not-leak"}'])

    def handler(_request):
        return httpx.Response(
            200,
            headers={"content-length": "129"},
            stream=stream,
        )

    with _mock_transport(handler), patch(
        "app.httpx_transport.json.loads"
    ) as decode, pytest.raises(BoundedHTTPResponseTooLarge) as error:
        post_json_bounded(
            "https://private-model.example/api/generate",
            json_payload={},
            timeout=3.0,
            max_response_bytes=128,
        )

    assert stream.iterated == 0
    decode.assert_not_called()
    assert "private-model.example" not in str(error.value)
    assert "must-not-leak" not in str(error.value)


def test_post_json_bounded_rejects_actual_oversize_before_any_json_decode():
    stream = _ChunkStream([b'{"private":', b'"must-not-leak"}'])

    def handler(_request):
        return httpx.Response(200, stream=stream)

    with _mock_transport(handler), patch(
        "app.httpx_transport.json.loads"
    ) as decode, pytest.raises(BoundedHTTPResponseTooLarge) as error:
        post_json_bounded(
            "https://private-model.example/api/generate",
            json_payload={},
            timeout=3.0,
            max_response_bytes=12,
        )

    assert stream.iterated > 0
    decode.assert_not_called()
    assert "private-model.example" not in str(error.value)
    assert "must-not-leak" not in str(error.value)


@pytest.mark.parametrize(
    "headers",
    [
        [("content-length", "-1")],
        [("content-length", "1, 1")],
        [("content-length", "one")],
        [("content-length", "1"), ("content-length", "2")],
    ],
)
def test_post_json_bounded_rejects_ambiguous_content_length(headers):
    stream = _ChunkStream([b'{}'])

    def handler(_request):
        return httpx.Response(200, headers=headers, stream=stream)

    with _mock_transport(handler), pytest.raises(BoundedHTTPResponseInvalid):
        post_json_bounded(
            "https://model.example/api/generate",
            json_payload={},
            timeout=3.0,
            max_response_bytes=128,
        )
    assert stream.iterated == 0


def test_post_json_bounded_rejects_compressed_response_before_read():
    stream = _ChunkStream([b'compressed-private-body'])

    def handler(_request):
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip"},
            stream=stream,
        )

    with _mock_transport(handler), pytest.raises(BoundedHTTPResponseInvalid):
        post_json_bounded(
            "https://model.example/api/generate",
            json_payload={},
            timeout=3.0,
            max_response_bytes=128,
        )
    assert stream.iterated == 0


def test_post_json_bounded_sanitizes_http_status_url_and_body():
    actual_url = "https://private-model.example/api/generate"

    def handler(_request):
        return httpx.Response(503, content=b"must-not-leak")

    with _mock_transport(handler), pytest.raises(httpx.HTTPStatusError) as error:
        post_json_bounded(
            actual_url,
            json_payload={},
            timeout=3.0,
            max_response_bytes=128,
        )

    assert error.value.response.status_code == 503
    assert error.value.response.content == b""
    assert "private-model.example" not in str(error.value)
    assert "must-not-leak" not in str(error.value)


def test_post_json_bounded_sanitizes_retryable_transport_error():
    actual_url = "https://private-model.example/api/generate"

    def handler(request):
        raise httpx.ConnectError(
            "must-not-leak private-model.example",
            request=request,
        )

    with _mock_transport(handler), pytest.raises(httpx.NetworkError) as error:
        post_json_bounded(
            actual_url,
            json_payload={},
            timeout=3.0,
            max_response_bytes=128,
        )

    assert "private-model.example" not in str(error.value)
    assert "must-not-leak" not in str(error.value)
