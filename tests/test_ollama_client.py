import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


def test_runtime_model_transport_uses_explicit_proxy_free_opener():
    import app.llm.ollama_client as client

    assert not any(
        isinstance(handler, urllib.request.ProxyHandler)
        for handler in client._DIRECT_OPENER.handlers
    )
    assert not any(
        isinstance(handler, (
            urllib.request.FileHandler,
            urllib.request.FTPHandler,
            urllib.request.DataHandler,
            urllib.request.UnknownHandler,
        ))
        for handler in client._DIRECT_OPENER.handlers
    )
    with patch.object(client._DIRECT_OPENER, "open") as direct_open, patch(
        "app.llm.ollama_client.urllib.request.urlopen"
    ) as ambient_open:
        response = direct_open.return_value.__enter__.return_value
        response.headers = {}
        response.read.return_value = b'{"models": []}'
        result = client.ping()

    assert result["reachable"] is True
    assert "models" not in result
    direct_open.assert_called_once()
    ambient_open.assert_not_called()


def test_runtime_model_transport_rejects_redirects():
    import app.llm.ollama_client as client

    redirect_handlers = [
        handler for handler in client._DIRECT_OPENER.handlers
        if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    assert len(redirect_handlers) == 1
    request = urllib.request.Request("http://127.0.0.1:11434/api/chat")
    with pytest.raises(urllib.error.HTTPError, match="redirect rejected"):
        redirect_handlers[0].redirect_request(
            request,
            None,
            307,
            "Temporary Redirect",
            {"Location": "https://unexpected.example/api/chat"},
            "https://unexpected.example/api/chat",
        )


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("HTTPS://Trusted-Ollama.Example:8443/", "configured Ollama endpoint"),
        ("http://[::1]:11434/", "loopback Ollama endpoint"),
        (
            "https://" + "user" + ":" + "secret" + "@trusted-ollama.example:8443/",
            "configured Ollama endpoint",
        ),
        ("http://[::1]:11434/private", "configured Ollama endpoint"),
        ("file:///private/model.sock", "configured Ollama endpoint"),
        ("https://host.invalid:99999/private", "configured Ollama endpoint"),
        ("https://[broken/private", "configured Ollama endpoint"),
    ],
)
def test_safe_endpoint_label_never_exposes_url_secrets(configured, expected):
    from app.llm.ollama_client import safe_endpoint_label

    assert safe_endpoint_label(configured) == expected


def test_ping_uses_safe_url_on_success_and_failure_without_raw_error_text():
    import app.llm.ollama_client as client

    valid_url = "HTTPS://Trusted-Ollama.Example:8443/"
    with patch.object(client, "OLLAMA_URL", valid_url), patch.object(
        client._DIRECT_OPENER, "open"
    ) as direct_open:
        response = direct_open.return_value.__enter__.return_value
        response.headers = {}
        response.read.return_value = b'{"models": []}'
        success = client.ping()

    assert success["reachable"] is True
    assert success["url"] == "configured Ollama endpoint"
    assert "models" not in success
    assert direct_open.call_args.args[0] == "https://trusted-ollama.example:8443/api/tags"

    secret_error = "socket failed for access_token=do-not-return"
    with patch.object(client, "OLLAMA_URL", valid_url), patch.object(
        client._DIRECT_OPENER,
        "open",
        side_effect=urllib.error.URLError(secret_error),
    ):
        failure = client.ping()

    assert failure["reachable"] is False
    assert failure["url"] == "configured Ollama endpoint"
    assert failure["error"] == "URLError"
    assert secret_error not in str(failure)


@pytest.mark.parametrize(
    "configured",
    [
        "file:///private/model.sock",
        "ftp://host.invalid/model",
        "data:text/plain,private",
        "http:///missing-authority",
        "http://",
        "http://" + "user" + ":" + "secret" + "@host.invalid/",
        "http://@host.invalid/",
        "http://host.invalid?",
        "http://host.invalid?token=private",
        "http://host.invalid#",
        "http://host.invalid#private",
        "http://host.invalid/private",
        "http://host.invalid//",
        " http://host.invalid/",
        "http://host.invalid/\n",
        "http://host.invalid/\x00",
        "http://host.invalid\\private",
        "http://[broken/",
        "http://host.invalid:",
        "http://host.invalid:+80",
        "http://host.invalid:0",
        "http://host.invalid:99999",
    ],
)
def test_invalid_endpoint_never_reaches_any_ollama_operation(configured):
    import app.llm.ollama_client as client

    with patch.object(client, "OLLAMA_URL", configured), patch.object(
        client._DIRECT_OPENER, "open"
    ) as direct_open:
        status = client.ping()
        assert status["reachable"] is False
        assert status["url"] == "configured Ollama endpoint"
        assert status["endpoint_scope"] == "configured"
        assert status["error"] == "OllamaConfigurationError"
        assert "models" not in status
        assert configured not in str(status)

        with pytest.raises(client.OllamaConfigurationError) as chat_error:
            client.chat([{"role": "user", "content": "private prompt"}])
        with pytest.raises(client.OllamaConfigurationError) as stream_error:
            client.chat_stream([{"role": "user", "content": "private prompt"}])

        direct_open.assert_not_called()
        assert configured not in str(chat_error.value)
        assert configured not in str(stream_error.value)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
        ("http://localhost:11434/", "http://localhost:11434"),
        ("HTTPS://Ollama.Example:443/", "https://ollama.example:443"),
        ("http://[2001:db8::1]:11434/", "http://[2001:db8::1]:11434"),
    ],
)
def test_normalize_ollama_base_accepts_only_an_origin(configured, expected):
    from app.llm.ollama_client import normalize_ollama_base

    assert normalize_ollama_base(configured) == expected


def test_chat_payload_includes_keep_alive():
    captured = {}

    def fake_post(base_url, path, payload, timeout):
        captured["base_url"] = base_url
        captured["payload"] = payload
        return {"message": {"content": "ответ"}, "done": True}

    with patch("app.llm.ollama_client._post", side_effect=fake_post):
        from app.llm.ollama_client import chat
        result = chat([{"role": "user", "content": "тест"}])

    assert captured["payload"]["keep_alive"] == "30m"
    assert captured["payload"]["options"]["num_predict"] == 2048
    assert captured["base_url"] == "http://127.0.0.1:11434"
    assert result == "ответ"


def test_chat_keep_alive_does_not_change_return_value():
    with patch("app.llm.ollama_client._post",
               return_value={"message": {"content": "привет"}, "done": True}):
        from app.llm.ollama_client import chat
        assert chat([]) == "привет"


@pytest.mark.parametrize(
    "envelope",
    [
        {},
        {"message": {"content": "complete-looking"}},
        {"message": {"content": "complete-looking"}, "done": False},
        {"message": {"content": "complete-looking"}, "done": 1},
        {"message": {"content": "complete-looking"}, "done": "true"},
        {"done": True},
        {"message": [], "done": True},
        {"message": {}, "done": True},
        {"message": {"content": None}, "done": True},
        {"message": {"content": 42}, "done": True},
    ],
)
def test_chat_rejects_incomplete_or_malformed_standard_envelope(envelope):
    import app.llm.ollama_client as client

    with patch("app.llm.ollama_client._post", return_value=envelope):
        with pytest.raises(client.OllamaProtocolError):
            client.chat([{"role": "user", "content": "q"}])


def test_chat_think_defaults_to_false():
    captured = {}

    def fake_post(base_url, path, payload, timeout):
        captured["payload"] = payload
        return {"message": {"content": "ok"}, "done": True}

    with patch("app.llm.ollama_client._post", side_effect=fake_post):
        from app.llm.ollama_client import chat
        chat([{"role": "user", "content": "q"}])

    assert captured["payload"]["think"] is False


def test_chat_think_true_when_requested():
    captured = {}

    def fake_post(base_url, path, payload, timeout):
        captured["payload"] = payload
        return {"message": {"content": "ok"}, "done": True}

    with patch("app.llm.ollama_client._post", side_effect=fake_post):
        from app.llm.ollama_client import chat
        chat([{"role": "user", "content": "q"}], think=True)

    assert captured["payload"]["think"] is True


def test_chat_recipient_denial_precedes_transport_open(monkeypatch):
    import app.llm.ollama_client as client

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch.object(client._DIRECT_OPENER, "open") as direct_open:
        with pytest.raises(client.PrivateModelRecipientError):
            client.chat([{"role": "user", "content": "private prompt"}])
    direct_open.assert_not_called()


def test_chat_remote_plaintext_denial_precedes_transport_even_with_ack():
    import app.llm.ollama_client as client

    with patch.object(
        client,
        "OLLAMA_URL",
        "http://model.internal:11434",
    ), patch.object(client._DIRECT_OPENER, "open") as direct_open:
        with pytest.raises(client.PrivateModelRecipientError):
            client.chat([{"role": "user", "content": "private prompt"}])
    direct_open.assert_not_called()


class _BoundedResponse:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return self.body if size < 0 else self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_ping_reads_at_most_json_limit_plus_probe_byte():
    import app.llm.ollama_client as client

    response = _BoundedResponse(b'{"models": []}')
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        assert client.ping()["reachable"] is True

    assert response.read_sizes == [client._MAX_JSON_RESPONSE_BYTES + 1]


def test_ping_rejects_oversized_declared_body_without_reading_or_leaking_it():
    import app.llm.ollama_client as client

    response = _BoundedResponse(
        b'access_token=must-not-leak',
        {"Content-Length": str(client._MAX_JSON_RESPONSE_BYTES + 1)},
    )
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        result = client.ping()

    assert result["reachable"] is False
    assert result["error"] == "OllamaResponseTooLarge"
    assert response.read_sizes == []
    assert "must-not-leak" not in str(result)


def test_chat_rejects_actual_body_over_limit_with_safe_exception():
    import app.llm.ollama_client as client

    secret = b'access_token=must-not-leak'
    with patch.object(client, "_MAX_JSON_RESPONSE_BYTES", 16), patch(
        "app.llm.ollama_client._urlopen",
        return_value=_BoundedResponse(secret),
    ):
        with pytest.raises(client.OllamaResponseTooLarge) as error:
            client.chat([{"role": "user", "content": "q"}])

    assert "must-not-leak" not in str(error.value)


@pytest.mark.parametrize(
    "header",
    ["-1", "+10", "1, 1", "not-a-number", "9" * 100],
)
def test_malformed_content_length_fails_closed(header):
    import app.llm.ollama_client as client

    response = _BoundedResponse(b'{"message": {"content": "ok"}}', {
        "Content-Length": header,
    })
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        with pytest.raises((client.OllamaProtocolError, client.OllamaResponseTooLarge)):
            client.chat([{"role": "user", "content": "q"}])

    assert response.read_sizes == []


def test_non_object_json_response_fails_with_safe_protocol_error():
    import app.llm.ollama_client as client

    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_BoundedResponse(b'["unexpected"]'),
    ):
        with pytest.raises(client.OllamaProtocolError):
            client.chat([{"role": "user", "content": "q"}])


@pytest.mark.parametrize(
    "body",
    [
        b'{"message":{"content":"accepted"},"done":false,"done":true}',
        b'{"message":{"content":"first"},"message":{"content":"accepted"},"done":true}',
        b'{"message":{"content":"accepted"},"done":true,"extra":NaN}',
        b'{"message":{"content":"accepted"},"done":true,"extra":Infinity}',
    ],
    ids=["duplicate-done", "duplicate-message", "nan", "infinity"],
)
def test_chat_rejects_ambiguous_or_nonstandard_json(body):
    import app.llm.ollama_client as client

    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_BoundedResponse(body),
    ):
        with pytest.raises(client.OllamaProtocolError):
            client.chat([{"role": "user", "content": "q"}])


@pytest.mark.parametrize(
    "configured",
    [
        "https://trusted-model.example",
        "https://127.0.0.1:11434",
        "HTTPS://Trusted-Model.Example:8443/",
    ],
)
def test_private_model_recipient_accepts_validated_https_without_ack(configured):
    import app.llm.ollama_client as client

    with patch.dict(os.environ, {client._PRIVATE_MODEL_ACK_ENV: ""}):
        accepted = client.require_private_model_recipient(configured)

    assert accepted.startswith("https://")


@pytest.mark.parametrize(
    "configured",
    [
        "http://127.0.0.1:11434",
        "http://localhost:11434/",
        "http://[::1]:11434",
    ],
)
@pytest.mark.parametrize("acknowledgement", ["1", "true", "TRUE", "yes", "on"])
def test_private_model_recipient_allows_acknowledged_literal_loopback(
    configured,
    acknowledgement,
):
    import app.llm.ollama_client as client

    with patch.dict(
        os.environ,
        {client._PRIVATE_MODEL_ACK_ENV: acknowledgement},
    ):
        assert client.require_private_model_recipient(configured).startswith("http://")


@pytest.mark.parametrize("acknowledgement", ["", "0", "false", "no", "random"])
def test_private_model_recipient_rejects_unacknowledged_loopback(acknowledgement):
    import app.llm.ollama_client as client

    with patch.dict(
        os.environ,
        {client._PRIVATE_MODEL_ACK_ENV: acknowledgement},
    ):
        with pytest.raises(client.PrivateModelRecipientError):
            client.require_private_model_recipient("http://127.0.0.1:11434")


@pytest.mark.parametrize(
    "configured",
    [
        "http://model.internal:11434",
        "http://192.168.1.20:11434",
        "http://127.0.0.2:11434",
        "http://localhost.example:11434",
    ],
)
def test_private_model_recipient_rejects_remote_http_even_with_ack(configured):
    import app.llm.ollama_client as client

    with patch.dict(os.environ, {client._PRIVATE_MODEL_ACK_ENV: "yes"}):
        with pytest.raises(client.PrivateModelRecipientError):
            client.require_private_model_recipient(configured)


def test_private_model_recipient_reads_ack_at_call_time_and_hides_bad_url():
    import app.llm.ollama_client as client

    with patch.dict(os.environ, {client._PRIVATE_MODEL_ACK_ENV: ""}):
        with pytest.raises(client.PrivateModelRecipientError):
            client.require_private_model_recipient("http://localhost:11434")
        os.environ[client._PRIVATE_MODEL_ACK_ENV] = "yes"
        assert (
            client.require_private_model_recipient("http://localhost:11434")
            == "http://localhost:11434"
        )

    secret_url = "https://user:secret@model.example/"
    with pytest.raises(client.PrivateModelRecipientError) as error:
        client.require_private_model_recipient(secret_url)
    assert secret_url not in str(error.value)
