from __future__ import annotations
import asyncio
import hashlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, List

from tools.intake.state import MAX_RETRY_ANCESTOR_DEPTH, MAX_RETRIES_PER_RUN

ROOT = Path(__file__).resolve().parents[2]
_ENV_PATH: Path = ROOT / ".env"
MAX_FETCH_LIMIT = 500


class FetchedMessages(list):
    """List-compatible result carrying a pseudonymous immutable peer identity."""

    def __init__(
        self,
        messages=(),
        source_identity: str = "",
        min_id: int = 0,
    ):
        super().__init__(messages)
        self.source_identity = source_identity
        self.min_id = min_id


def _canonical_source_identity(entity) -> str:
    """Hash Telegram's immutable peer type/id before it leaves the fetcher."""
    peer_id = getattr(entity, "id", None)
    if peer_id is None:
        raise ValueError("Telegram entity has no immutable peer ID")
    peer_type = type(entity).__name__.casefold()
    payload = f"{peer_type}:{int(peer_id)}".encode("utf-8")
    digest = hashlib.sha256(b"telegram-peer-v1\0" + payload).hexdigest()
    return f"telegram-peer-sha256:{digest}"


def load_credentials() -> dict:
    """Load Telegram credentials from process env or an ignored root .env."""
    file_values = {}
    if _ENV_PATH.exists():
        from dotenv import dotenv_values
        file_values = dotenv_values(str(_ENV_PATH))
    values = {
        key: os.environ.get(key) or file_values.get(key)
        for key in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION_STRING")
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise FileNotFoundError(
            "Telegram credentials are missing. Set the variables documented in .env.example."
        )
    return {
        "api_id": int(values["TELEGRAM_API_ID"]),
        "api_hash": str(values["TELEGRAM_API_HASH"]),
        "session": str(values["TELEGRAM_SESSION_STRING"]),
    }


def _msg_to_dict(msg, source_identity: str = "") -> dict:
    """Конвертировать Telethon Message в plain dict."""
    url = ""
    if hasattr(msg.peer_id, "channel_id"):
        url = f"https://t.me/c/{abs(msg.peer_id.channel_id)}/{msg.id}"
    reply_to_id = None
    rt = getattr(msg, "reply_to", None)
    if rt is not None:
        reply_to_id = getattr(rt, "reply_to_msg_id", None)
        if not isinstance(reply_to_id, int):
            reply_to_id = None
    thread_root_id = getattr(rt, "reply_to_top_id", None) if rt is not None else None
    if not isinstance(thread_root_id, int):
        thread_root_id = None
    return {
        "id": msg.id,
        "date_iso": msg.date.isoformat(),
        "text": msg.text or "",
        "sender_id": msg.sender_id,
        "url": url,
        "reply_to_id": reply_to_id,
        "thread_root_id": thread_root_id,
        "context_only": False,
        "source_identity": source_identity,
    }


def group_threads(msgs: List[dict]) -> List[List[dict]]:
    """Сгруппировать плоский список сообщений в треды по цепочке reply_to_id.

    Возвращает список тредов; каждый тред — [корень, ответ1, ответ2, ...].
    Сообщения не принадлежащие ни одному треду — одноэлементные списки.
    """
    by_id: dict[tuple[str, int], dict] = {}
    for message in sorted(msgs, key=lambda item: int(item["id"])):
        namespace = str(message.get("retry_event_key") or "")
        by_id.setdefault((namespace, int(message["id"])), message)
    ordered = list(by_id.values())
    groups: dict[tuple[str, int], List[dict]] = {}

    def _root_id(message: dict) -> int:
        namespace = str(message.get("retry_event_key") or "")
        declared_root = message.get("thread_root_id")
        if isinstance(declared_root, int):
            return declared_root
        current = message
        seen: set[int] = set()
        while True:
            current_id = int(current["id"])
            if current_id in seen:
                return min(seen)
            seen.add(current_id)
            parent_id = current.get("reply_to_id")
            parent_key = (namespace, parent_id) if isinstance(parent_id, int) else None
            if parent_key is None or parent_key not in by_id:
                return current_id
            current = by_id[parent_key]

    for message in ordered:
        namespace = str(message.get("retry_event_key") or "")
        groups.setdefault((namespace, _root_id(message)), []).append(message)

    threads = [sorted(thread, key=lambda message: int(message["id"])) for thread in groups.values()]
    return sorted(threads, key=lambda thread: int(thread[0]["id"]))


async def _fetch_async(
    chat_id: str,
    limit: int,
    min_id: int,
    creds: dict,
    reverse: bool = True,
    cursor_resolver: Callable[[str], int] | None = None,
    retry_resolver: Callable[[str], List[dict]] | None = None,
) -> List[dict]:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    async with TelegramClient(
        StringSession(creds["session"]), creds["api_id"], creds["api_hash"]
    ) as client:
        entity = await client.get_entity(chat_id)
        source_identity = _canonical_source_identity(entity)
        resolved_min_id = (
            int(cursor_resolver(source_identity))
            if cursor_resolver is not None
            else min_id
        )
        if resolved_min_id < 0:
            raise ValueError("resolved min_id must be non-negative")
        messages = await client.get_messages(
            entity, limit=limit, min_id=resolved_min_id, reverse=reverse
        )
        page = [_msg_to_dict(message, source_identity) for message in messages]

        # Pull bounded ancestor context for replies whose parent precedes the page.
        # Context rows are never used to advance the forward checkpoint.
        known = {message["id"] for message in page}
        frontier = {
            ancestor_id
            for message in page
            for ancestor_id in (message.get("reply_to_id"), message.get("thread_root_id"))
            if isinstance(ancestor_id, int) and ancestor_id not in known
        }
        context: List[dict] = []
        for _ in range(8):
            if not frontier:
                break
            parents = await client.get_messages(entity, ids=sorted(frontier))
            converted = []
            for parent in parents:
                if parent is None or parent.id in known:
                    continue
                item = _msg_to_dict(parent, source_identity)
                item["context_only"] = True
                converted.append(item)
                known.add(item["id"])
            context.extend(converted)
            frontier = {
                ancestor_id
                for item in converted
                for ancestor_id in (item.get("reply_to_id"), item.get("thread_root_id"))
                if isinstance(ancestor_id, int) and ancestor_id not in known
            }

        retry_context: List[dict] = []
        retry_specs = retry_resolver(source_identity) if retry_resolver is not None else []
        for spec in list(retry_specs or [])[:MAX_RETRIES_PER_RUN]:
            if not isinstance(spec, Mapping):
                continue
            retry_key = spec.get("event_key")
            source_message_id = spec.get("source_message_id")
            requested_depth = spec.get("ancestor_depth")
            if (
                not isinstance(retry_key, str)
                or not retry_key
                or isinstance(source_message_id, bool)
                or not isinstance(source_message_id, int)
                or source_message_id <= 0
                or isinstance(requested_depth, bool)
                or not isinstance(requested_depth, int)
            ):
                continue
            depth = max(1, min(requested_depth, MAX_RETRY_ANCESTOR_DEPTH))
            retry_messages = await client.get_messages(entity, ids=[source_message_id])
            retry_known: set[int] = set()
            converted_retry: List[dict] = []
            for source_message in retry_messages:
                if source_message is None:
                    continue
                item = _msg_to_dict(source_message, source_identity)
                item["retry_event_key"] = retry_key
                item["retry_source_message_id"] = source_message_id
                item["context_only"] = False
                converted_retry.append(item)
                retry_known.add(item["id"])

            retry_frontier = {
                ancestor_id
                for item in converted_retry
                for ancestor_id in (item.get("reply_to_id"), item.get("thread_root_id"))
                if isinstance(ancestor_id, int) and ancestor_id not in retry_known
            }
            for _ in range(depth):
                if not retry_frontier:
                    break
                parents = await client.get_messages(entity, ids=sorted(retry_frontier))
                new_items = []
                for parent in parents:
                    if parent is None or parent.id in retry_known:
                        continue
                    item = _msg_to_dict(parent, source_identity)
                    item["retry_event_key"] = retry_key
                    item["retry_source_message_id"] = source_message_id
                    item["context_only"] = True
                    new_items.append(item)
                    retry_known.add(item["id"])
                converted_retry.extend(new_items)
                retry_frontier = {
                    ancestor_id
                    for item in new_items
                    for ancestor_id in (item.get("reply_to_id"), item.get("thread_root_id"))
                    if isinstance(ancestor_id, int) and ancestor_id not in retry_known
                }
            retry_context.extend(converted_retry)

        return FetchedMessages(
            sorted(
                page + context + retry_context,
                key=lambda message: (
                    str(message.get("retry_event_key") or ""),
                    int(message["id"]),
                ),
            ),
            source_identity=source_identity,
            min_id=resolved_min_id,
        )


def fetch_messages(
    chat_id: str,
    limit: int = 50,
    min_id: int = 0,
    reverse: bool = True,
    cursor_resolver: Callable[[str], int] | None = None,
    retry_resolver: Callable[[str], List[dict]] | None = None,
) -> List[dict]:
    """Load a forward page plus bounded parent context. Credentials come from env.

    reverse=True: хронологический порядок (от старых к новым) — для пагинации вперёд.
    """
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_FETCH_LIMIT
    ):
        raise ValueError(f"limit must be between 1 and {MAX_FETCH_LIMIT}")
    if min_id < 0:
        raise ValueError("min_id must be non-negative")
    creds = load_credentials()
    options = {
        "reverse": reverse,
        "cursor_resolver": cursor_resolver,
    }
    if retry_resolver is not None:
        options["retry_resolver"] = retry_resolver
    return asyncio.run(_fetch_async(chat_id, limit, min_id, creds, **options))
