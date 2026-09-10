from __future__ import annotations
import asyncio
import sys
from types import SimpleNamespace
import pytest
from unittest.mock import MagicMock
import tools.intake.fetcher as _ft


def _make_msg(
    id_=42,
    text="Текст",
    channel_id=999,
    sender_id=1001,
    reply_to_id=None,
    thread_root_id=None,
):
    msg = MagicMock()
    msg.id = id_
    msg.date.isoformat.return_value = "2026-06-19T10:00:00+00:00"
    msg.text = text
    msg.sender_id = sender_id
    peer = MagicMock(spec=["channel_id"])
    peer.channel_id = channel_id
    msg.peer_id = peer
    msg.reply_to = (
        SimpleNamespace(
            reply_to_msg_id=reply_to_id,
            reply_to_top_id=thread_root_id,
        )
        if reply_to_id is not None or thread_root_id is not None
        else None
    )
    return msg


def test_msg_to_dict_channel_url():
    result = _ft._msg_to_dict(_make_msg())
    assert result["id"] == 42
    assert result["text"] == "Текст"
    assert "t.me" in result["url"]
    assert result["sender_id"] == 1001


def test_msg_to_dict_empty_text():
    result = _ft._msg_to_dict(_make_msg(text=""))
    assert result["text"] == ""


def test_msg_to_dict_no_channel_attr():
    msg = MagicMock()
    msg.id = 1
    msg.date.isoformat.return_value = "2026-06-19T10:00:00+00:00"
    msg.text = "hi"
    msg.sender_id = 2
    msg.peer_id = MagicMock(spec=[])  # нет channel_id
    result = _ft._msg_to_dict(msg)
    assert result["url"] == ""


def test_load_credentials_missing_env(tmp_path, monkeypatch):
    monkeypatch.setattr(_ft, "_ENV_PATH", tmp_path / "no.env")
    with pytest.raises(FileNotFoundError, match=".env"):
        _ft.load_credentials()


def test_fetch_messages_defaults_to_forward_pagination(monkeypatch):
    captured = {}

    async def fake_fetch(
        chat_id, limit, min_id, creds, reverse, cursor_resolver=None
    ):
        captured.update(
            chat_id=chat_id,
            limit=limit,
            min_id=min_id,
            reverse=reverse,
            cursor_resolver=cursor_resolver,
        )
        return []

    monkeypatch.setattr(_ft, "load_credentials", lambda: {"api_id": 1, "api_hash": "x", "session": "s"})
    monkeypatch.setattr(_ft, "_fetch_async", fake_fetch)
    assert _ft.fetch_messages("chat", limit=50, min_id=100) == []
    assert captured == {
        "chat_id": "chat",
        "limit": 50,
        "min_id": 100,
        "reverse": True,
        "cursor_resolver": None,
    }


@pytest.mark.parametrize(
    "limit,min_id",
    [(0, 0), (-1, 0), (501, 0), (True, 0), ("50", 0), (1, -1)],
)
def test_fetch_messages_rejects_invalid_cursor(limit, min_id, monkeypatch):
    monkeypatch.setattr(_ft, "load_credentials", lambda: pytest.fail("credentials should not be read"))
    with pytest.raises(ValueError):
        _ft.fetch_messages("chat", limit=limit, min_id=min_id)


def test_group_threads_is_chronological_for_unsorted_nested_replies():
    messages = [
        {"id": 4, "reply_to_id": 2, "text": "four"},
        {"id": 3, "reply_to_id": 1, "text": "three"},
        {"id": 1, "reply_to_id": None, "text": "one"},
        {"id": 2, "reply_to_id": 1, "text": "two"},
    ]
    threads = _ft.group_threads(messages)
    assert [[message["id"] for message in thread] for thread in threads] == [[1, 2, 3, 4]]


def test_group_threads_deduplicates_ids_and_survives_reply_cycle():
    messages = [
        {"id": 2, "reply_to_id": 1, "text": "two"},
        {"id": 1, "reply_to_id": 2, "text": "one"},
        {"id": 2, "reply_to_id": 1, "text": "duplicate"},
    ]
    threads = _ft.group_threads(messages)
    assert [[message["id"] for message in thread] for thread in threads] == [[1, 2]]


def test_group_threads_uses_telegram_top_level_identity_across_missing_ancestors():
    messages = [
        {"id": 1, "reply_to_id": None, "thread_root_id": None, "text": "root"},
        {"id": 20, "reply_to_id": 19, "thread_root_id": 1, "text": "deep"},
    ]
    threads = _ft.group_threads(messages)
    assert [[message["id"] for message in thread] for thread in threads] == [[1, 20]]


def test_msg_to_dict_keeps_telegram_top_level_identity():
    result = _ft._msg_to_dict(_make_msg(id_=20, reply_to_id=19, thread_root_id=1))
    assert result["reply_to_id"] == 19
    assert result["thread_root_id"] == 1


def test_fetch_async_keeps_non_text_watermark_and_loads_parent_context(monkeypatch):
    calls = []
    page = [
        _make_msg(id_=102, text="reply", reply_to_id=99),
        _make_msg(id_=103, text=""),
    ]
    parent = _make_msg(id_=99, text="question")

    class FakeClient:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_entity(self, chat_id):
            return SimpleNamespace(id=777)

        async def get_messages(self, chat_id, **kwargs):
            calls.append(kwargs)
            return [parent] if "ids" in kwargs else page

    monkeypatch.setitem(sys.modules, "telethon", SimpleNamespace(TelegramClient=FakeClient))
    monkeypatch.setitem(
        sys.modules,
        "telethon.sessions",
        SimpleNamespace(StringSession=lambda value: value),
    )
    result = asyncio.run(
        _ft._fetch_async(
            "chat",
            limit=2,
            min_id=100,
            creds={"session": "s", "api_id": 1, "api_hash": "h"},
            cursor_resolver=lambda identity: 101
            if identity.startswith("telegram-peer-sha256:")
            else pytest.fail("cursor resolved before immutable peer identity"),
        )
    )
    assert [message["id"] for message in result] == [99, 102, 103]
    assert [message["context_only"] for message in result] == [True, False, False]
    assert result.source_identity.startswith("telegram-peer-sha256:")
    assert result.min_id == 101
    assert all(message["source_identity"] == result.source_identity for message in result)
    assert result[-1]["text"] == ""
    assert calls[0] == {"limit": 2, "min_id": 101, "reverse": True}
    assert calls[1] == {"ids": [99]}
