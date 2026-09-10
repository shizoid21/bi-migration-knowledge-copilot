import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


# ── ThinkStripper tests ──────────────────────────────────────────────────────

def test_strips_complete_think_block_in_one_chunk():
    from app.llm.ollama_client import ThinkStripper
    s = ThinkStripper()
    assert s.feed("<think>рассуждение</think>ответ") == "ответ"


def test_strips_think_block_across_chunks():
    from app.llm.ollama_client import ThinkStripper
    s = ThinkStripper()
    assert s.feed("<think>") == ""
    assert s.feed("рассуждение") == ""
    assert s.feed("</think>") == ""
    assert s.feed("ответ") == "ответ"


def test_passes_through_text_without_think():
    from app.llm.ollama_client import ThinkStripper
    s = ThinkStripper()
    assert s.feed("прямой ответ") == "прямой ответ"


def test_buffers_partial_think_tag():
    from app.llm.ollama_client import ThinkStripper
    s = ThinkStripper()
    assert s.feed("<thi") == ""       # неполный тег — ждём
    assert s.feed("nk>x</think>A") == "A"


def test_passes_through_after_think_done():
    from app.llm.ollama_client import ThinkStripper
    s = ThinkStripper()
    s.feed("<think>r</think>")
    assert s.feed("first") == "first"
    assert s.feed(" second") == " second"


def test_think_stripper_discards_hidden_reasoning_while_retaining_split_close():
    from app.llm.ollama_client import ThinkStripper

    s = ThinkStripper()
    assert s.feed("<think>" + "reasoning" * 10_000) == ""
    assert len(s._buf) <= len("</think>") - 1
    assert s.feed("</think>answer") == "answer"


def test_think_stripper_rejects_unbounded_pre_tag_state():
    import app.llm.ollama_client as client

    with patch.object(client, "_MAX_THINK_BUFFER_CHARS", 8):
        s = client.ThinkStripper()
        with pytest.raises(client.OllamaResponseTooLarge):
            s.feed(" " * 9)


# ── chat_stream tests ─────────────────────────────────────────────────────────

class _ChunkedResponse:
    def __init__(self, body, *, headers=None, fragment_size=None):
        self._body = body
        self._offset = 0
        self.headers = headers or {}
        self.fragment_size = fragment_size
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self._offset >= len(self._body):
            return b""
        if self.fragment_size is not None:
            size = min(size, self.fragment_size)
        end = len(self._body) if size < 0 else self._offset + size
        out = self._body[self._offset:end]
        self._offset += len(out)
        return out

    def __iter__(self):
        raise AssertionError("stream parser must not use unbounded line iteration")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_stream_mock(chunks, *, fragment_size=None, headers=None):
    """Фейковый urllib response: NDJSON строки."""
    lines = [
        json.dumps({"message": {"content": c}, "done": False}).encode() + b"\n"
        for c in chunks
    ]
    lines.append(
        json.dumps({"message": {"content": ""}, "done": True}).encode()
        + b"\n"
    )
    return _ChunkedResponse(
        b"".join(lines),
        fragment_size=fragment_size,
        headers=headers,
    )


def test_chat_stream_yields_chunks():
    with patch("app.llm.ollama_client._urlopen",
               return_value=_make_stream_mock(["hello ", "world"])):
        from app.llm.ollama_client import chat_stream
        result = list(chat_stream([{"role": "user", "content": "test"}]))
    assert result == ["hello ", "world"]


def test_chat_stream_skips_empty_content():
    lines = [
        json.dumps({"message": {"content": ""}, "done": False}).encode() + b"\n",
        json.dumps({"message": {"content": "текст"}, "done": False}).encode() + b"\n",
        json.dumps({"message": {"content": ""}, "done": True}).encode() + b"\n",
    ]
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(b"".join(lines), fragment_size=3),
    ):
        from app.llm.ollama_client import chat_stream
        result = list(chat_stream([{"role": "user", "content": "test"}]))
    assert result == ["текст"]


def test_chat_stream_payload_has_stream_true_and_keep_alive():
    captured = {}

    def fake_urlopen(req, timeout):
        captured["body"] = json.loads(req.data)
        return _make_stream_mock([])

    with patch("app.llm.ollama_client._urlopen", side_effect=fake_urlopen):
        from app.llm.ollama_client import chat_stream
        list(chat_stream([{"role": "user", "content": "q"}]))

    assert captured["body"]["stream"] is True
    assert captured["body"]["keep_alive"] == "30m"
    assert captured["body"]["options"]["num_predict"] == 2048


def _capture_stream_body(think_kwargs):
    captured = {}

    def fake_urlopen(req, timeout):
        captured["body"] = json.loads(req.data)
        return _make_stream_mock([])

    with patch("app.llm.ollama_client._urlopen", side_effect=fake_urlopen):
        from app.llm.ollama_client import chat_stream
        list(chat_stream([{"role": "user", "content": "q"}], **think_kwargs))
    return captured["body"]


def test_chat_stream_think_defaults_to_false():
    assert _capture_stream_body({})["think"] is False


def test_chat_stream_think_true_when_requested():
    assert _capture_stream_body({"think": True})["think"] is True


def test_chat_stream_recipient_denial_precedes_transport_open(monkeypatch):
    import app.llm.ollama_client as client

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    stream = client.chat_stream([{"role": "user", "content": "private prompt"}])
    with patch.object(client._DIRECT_OPENER, "open") as direct_open:
        with pytest.raises(client.PrivateModelRecipientError):
            next(stream)
    direct_open.assert_not_called()


def test_chat_stream_uses_fixed_reads_and_handles_split_ndjson():
    response = _make_stream_mock(["alpha", "beta"], fragment_size=2)
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        from app.llm.ollama_client import _STREAM_READ_CHUNK_BYTES, chat_stream

        assert list(chat_stream([{"role": "user", "content": "q"}])) == [
            "alpha",
            "beta",
        ]

    assert response.read_sizes
    assert all(0 < size <= _STREAM_READ_CHUNK_BYTES for size in response.read_sizes)


@pytest.mark.parametrize(
    "invalid_record",
    [
        b"{not-json}\n",
        b"\xff\n",
        b"[]\n",
        b"\x0b\n",
        b"\x0c\n",
        b"\xc2\xa0\n",
        (
            b'\xc2\xa0{"message":{"content":"invalid-prefix"},'
            b'"done":false}\n'
        ),
    ],
    ids=[
        "malformed-json",
        "invalid-utf8",
        "non-mapping-json",
        "vertical-tab",
        "form-feed",
        "non-breaking-space",
        "non-breaking-space-prefix",
    ],
)
def test_chat_stream_rejects_invalid_nonblank_record_after_valid_content(
    invalid_record,
):
    import app.llm.ollama_client as client

    first = json.dumps({
        "message": {"content": "complete-looking"},
        "done": False,
    }).encode() + b"\n"
    terminal = json.dumps({
        "message": {"content": ""},
        "done": True,
    }).encode() + b"\n"
    response = _ChunkedResponse(first + invalid_record + terminal)
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "complete-looking"
        with pytest.raises(client.OllamaProtocolError):
            next(stream)


@pytest.mark.parametrize(
    "record",
    [
        b'{"message":{"content":"accepted"},"done":false,"done":true}\n',
        b'{"message":{"content":"first","content":"accepted"},"done":true}\n',
        b'{"message":{"content":"accepted"},"done":true,"extra":NaN}\n',
        b'{"message":{"content":"accepted"},"done":true,"extra":-Infinity}\n',
    ],
    ids=["duplicate-done", "duplicate-content", "nan", "negative-infinity"],
)
def test_chat_stream_rejects_ambiguous_or_nonstandard_json(record):
    import app.llm.ollama_client as client

    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(record),
    ):
        with pytest.raises(client.OllamaProtocolError):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


@pytest.mark.parametrize(
    "done_value",
    [pytest.param("false", id="truthy-false-string"), "true", 1, 0, None],
)
def test_chat_stream_rejects_non_boolean_done_before_yield(done_value):
    import app.llm.ollama_client as client

    record = json.dumps({
        "message": {"content": "must-not-be-yielded"},
        "done": done_value,
    }).encode() + b"\n"
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(record),
    ):
        with pytest.raises(client.OllamaProtocolError):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


@pytest.mark.parametrize(
    "record",
    [
        {"message": {"content": "missing done"}},
        {"done": False},
        {"message": [], "done": False},
        {"message": {}, "done": False},
        {"message": {"content": None}, "done": False},
    ],
)
def test_chat_stream_rejects_malformed_record_envelope(record):
    import app.llm.ollama_client as client

    body = json.dumps(record).encode() + b"\n"
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(body),
    ):
        with pytest.raises(client.OllamaProtocolError):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_rejects_eof_after_valid_content_before_terminal():
    import app.llm.ollama_client as client

    body = json.dumps({
        "message": {"content": "complete-looking"},
        "done": False,
    }).encode() + b"\n"
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(body),
    ):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "complete-looking"
        with pytest.raises(client.OllamaProtocolError):
            next(stream)


def test_chat_stream_rejects_empty_eof_without_terminal():
    import app.llm.ollama_client as client

    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(b""),
    ):
        with pytest.raises(client.OllamaProtocolError):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_rejects_any_nonblank_record_after_terminal():
    import app.llm.ollama_client as client

    terminal = json.dumps({
        "message": {"content": "complete"},
        "done": True,
    }).encode() + b"\n"
    trailing = json.dumps({
        "message": {"content": "trailing"},
        "done": False,
    }).encode() + b"\n"
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(terminal + trailing),
    ):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "complete"
        with pytest.raises(client.OllamaProtocolError):
            next(stream)


def test_chat_stream_rejects_non_json_unicode_whitespace_after_terminal():
    import app.llm.ollama_client as client

    terminal = json.dumps({
        "message": {"content": "complete"},
        "done": True,
    }).encode() + b"\n"
    with patch(
        "app.llm.ollama_client._urlopen",
        return_value=_ChunkedResponse(terminal + b"\xc2\xa0\n"),
    ):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "complete"
        with pytest.raises(client.OllamaProtocolError):
            next(stream)


def test_chat_stream_accepts_blank_crlf_and_terminal_without_final_newline():
    content = json.dumps({
        "message": {"content": "ok"},
        "done": False,
    }).encode()
    terminal = json.dumps({
        "message": {"content": ""},
        "done": True,
    }).encode()
    response = _ChunkedResponse(
        b" \t\r\n" + content + b"\r\n\t \r\n" + terminal
    )
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        from app.llm.ollama_client import chat_stream

        assert list(chat_stream([{"role": "user", "content": "q"}])) == ["ok"]


def test_chat_stream_rejects_oversized_declared_content_length_before_read():
    import app.llm.ollama_client as client

    response = _make_stream_mock(
        ["never read"],
        headers={"Content-Length": str(client._MAX_STREAM_RESPONSE_BYTES + 1)},
    )
    with patch("app.llm.ollama_client._urlopen", return_value=response):
        with pytest.raises(client.OllamaResponseTooLarge):
            list(client.chat_stream([{"role": "user", "content": "q"}]))

    assert response.read_sizes == []


def test_chat_stream_rejects_newline_free_line_over_limit():
    import app.llm.ollama_client as client

    response = _ChunkedResponse(b"x" * 65, fragment_size=7)
    with (
        patch.object(client, "_MAX_STREAM_LINE_BYTES", 64),
        patch.object(client, "_MAX_STREAM_RESPONSE_BYTES", 128),
        patch("app.llm.ollama_client._urlopen", return_value=response),
    ):
        with pytest.raises(client.OllamaResponseTooLarge):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_rejects_total_wire_bytes_even_with_short_lines():
    import app.llm.ollama_client as client

    record = json.dumps({
        "message": {"content": ""},
        "done": False,
    }, separators=(",", ":")).encode() + b"\n"
    body = record * 3
    response = _ChunkedResponse(body, fragment_size=11)
    with (
        patch.object(client, "_MAX_STREAM_RESPONSE_BYTES", 64),
        patch("app.llm.ollama_client._urlopen", return_value=response),
    ):
        with pytest.raises(client.OllamaResponseTooLarge):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_caps_nonempty_network_reads():
    import app.llm.ollama_client as client

    response = _ChunkedResponse(b'{}\n{}\n{}\n', fragment_size=1)
    with (
        patch.object(client, "_MAX_STREAM_READS", 2),
        patch("app.llm.ollama_client._urlopen", return_value=response),
    ):
        with pytest.raises(client.OllamaResponseTooLarge):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_caps_ndjson_record_count():
    import app.llm.ollama_client as client

    record = json.dumps({
        "message": {"content": ""},
        "done": False,
    }).encode() + b"\n"
    response = _ChunkedResponse(record * 3)
    with (
        patch.object(client, "_MAX_STREAM_RECORDS", 2),
        patch("app.llm.ollama_client._urlopen", return_value=response),
    ):
        with pytest.raises(client.OllamaResponseTooLarge):
            list(client.chat_stream([{"role": "user", "content": "q"}]))


def test_chat_stream_rejects_excess_content_chunks():
    import app.llm.ollama_client as client

    with (
        patch.object(client, "_MAX_STREAM_CHUNKS", 2),
        patch(
            "app.llm.ollama_client._urlopen",
            return_value=_make_stream_mock(["a", "b", "c"]),
        ),
    ):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "a"
        assert next(stream) == "b"
        with pytest.raises(client.OllamaResponseTooLarge):
            next(stream)


def test_chat_stream_rejects_excess_generated_text_bytes():
    import app.llm.ollama_client as client

    with (
        patch.object(client, "_MAX_STREAM_TEXT_BYTES", 3),
        patch(
            "app.llm.ollama_client._urlopen",
            return_value=_make_stream_mock(["ab", "cd"]),
        ),
    ):
        stream = client.chat_stream([{"role": "user", "content": "q"}])
        assert next(stream) == "ab"
        with pytest.raises(client.OllamaResponseTooLarge):
            next(stream)


class _TagsResponse:
    def __init__(self, names):
        self._body = json.dumps({"models": [{"name": name} for name in names]}).encode()

    def read(self, size=-1):
        return self._body if size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_ping_requires_exact_tag_when_requested():
    with patch("app.llm.ollama_client.OLLAMA_MODEL", "qwen3:14b"), \
         patch(
             "app.llm.ollama_client._urlopen",
             return_value=_TagsResponse(["qwen3:8b"]),
         ):
        from app.llm.ollama_client import ping

        assert ping()["model_available"] is False


def test_ping_accepts_base_match_only_for_untagged_configuration():
    with patch("app.llm.ollama_client.OLLAMA_MODEL", "qwen3"), \
         patch(
             "app.llm.ollama_client._urlopen",
             return_value=_TagsResponse(["qwen3:8b"]),
         ):
        from app.llm.ollama_client import ping

        assert ping()["model_available"] is True
