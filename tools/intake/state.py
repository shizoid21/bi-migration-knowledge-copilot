from __future__ import annotations
import hashlib
import json
import os
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[2]
STATE_PATH: Path = ROOT / "tools" / "intake_state.json"
MAX_REPLAY_MESSAGES = 64
MAX_REPLAY_MESSAGE_CHARS = 8_000
MAX_REPLAY_CHARS = 32_000
RETRY_DEPTH_STEP = 8
MAX_RETRY_ANCESTOR_DEPTH = 64
MAX_RETRIES_PER_RUN = 16
MAX_TRANSIENT_RETRY_ATTEMPTS = 3
MAX_ANCESTOR_RETRY_ATTEMPTS = 8
STATE_LOCK_TIMEOUT_SECONDS = 10.0
STATE_REPLACE_TIMEOUT_SECONDS = 2.0
_STATE_THREAD_LOCK = threading.RLock()


class ThreadSnapshot(list):
    """A list-compatible replay snapshot carrying its fail-closed limit state."""

    def __init__(self, values=(), *, limit_exceeded: bool = False):
        super().__init__(values)
        self.limit_exceeded = limit_exceeded


def _chat_key(chat_id: str) -> str:
    """Return a stable pseudonymous key; never persist the raw chat identifier."""
    normalized = str(chat_id).strip().casefold().encode("utf-8")
    return "sha256:" + hashlib.sha256(b"telegram-intake-state-v1\0" + normalized).hexdigest()


def checkpoint_scope_key(source_identity: str, db_path: Path | str) -> str:
    """Bind a checkpoint to both the immutable Telegram peer and target DB."""
    resolved_db = os.path.normcase(
        str(Path(db_path).expanduser().resolve(strict=False))
    )
    payload = (
        f"{resolved_db}\0{str(source_identity).strip().casefold()}".encode("utf-8")
    )
    return "sha256:" + hashlib.sha256(
        b"telegram-intake-checkpoint-scope-v1\0" + payload
    ).hexdigest()


def event_key(source_identity: str, root_message_id: int) -> str:
    """Stable pseudonymous identity for one source thread."""
    payload = f"{str(source_identity).strip().casefold()}\0{int(root_message_id)}".encode("utf-8")
    return hashlib.sha256(b"telegram-intake-event-v1\0" + payload).hexdigest()


def message_key(source_identity: str, message_id: int) -> str:
    """Pseudonymous per-message identity for the local thread replay cache."""
    payload = f"{str(source_identity).strip()}\0{int(message_id)}".encode("utf-8")
    return hashlib.sha256(b"telegram-intake-message-v1\0" + payload).hexdigest()


def content_fingerprint(messages: Iterable[dict]) -> str:
    """Hash thread shape/content so edited or extended threads can be reprocessed."""
    canonical = []
    for message in messages:
        if message.get("message_key"):
            identity = str(message["message_key"])
        else:
            identity = f"source-message:{int(message['id'])}"
        canonical.append(
            {
                "identity": identity,
                "source_ordinal": message.get("source_ordinal"),
                "date_iso": str(message.get("date_iso") or ""),
                "text": str(message.get("text") or ""),
            }
        )
    canonical.sort(key=lambda item: item["identity"])
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def get_ingestion_event(conn, key: str):
    """Return an event ledger row without exposing source identifiers."""
    return conn.execute(
        "SELECT event_key, content_fingerprint, status, case_id "
        "FROM ingestion_events WHERE event_key=?",
        (key,),
    ).fetchone()


def record_ingestion_event(
    conn,
    key: str,
    fingerprint: str,
    status: str,
    case_id: str | None = None,
) -> None:
    """Record a disposition in the caller's current DB transaction."""
    conn.execute(
        """
        INSERT INTO ingestion_events(event_key, content_fingerprint, status, case_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(event_key) DO UPDATE SET
            content_fingerprint=excluded.content_fingerprint,
            status=excluded.status,
            case_id=excluded.case_id,
            processed_at=datetime('now')
        """,
        (key, fingerprint, status, case_id),
    )


def ensure_retry_schema(conn) -> None:
    """Create/migrate the private durable retry queue."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ingestion_retries (
            event_key TEXT PRIMARY KEY
                REFERENCES ingestion_events(event_key) ON DELETE CASCADE,
            source_identity TEXT NOT NULL,
            source_message_id INTEGER NOT NULL,
            ancestor_depth INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 1,
            retry_kind TEXT NOT NULL DEFAULT 'incomplete_context',
            retry_fingerprint TEXT NOT NULL DEFAULT '',
            updated_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(ingestion_retries)").fetchall()
    }
    if "retry_kind" not in columns:
        conn.execute(
            "ALTER TABLE ingestion_retries ADD COLUMN retry_kind TEXT NOT NULL "
            "DEFAULT 'incomplete_context'"
        )
    if "retry_fingerprint" not in columns:
        conn.execute(
            "ALTER TABLE ingestion_retries ADD COLUMN retry_fingerprint TEXT NOT NULL "
            "DEFAULT ''"
        )


def queue_ingestion_retry(
    conn,
    key: str,
    source_identity: str,
    source_message_id: int,
    *,
    retry_kind: str = "incomplete_context",
    retry_fingerprint: str | None = None,
    max_attempts: int | None = None,
) -> bool:
    """Queue a durable retry, returning ``False`` once its attempt budget is spent.

    An attempt is counted when a failed processing attempt is queued.  The row is
    removed at the terminal attempt so a checkpoint replay cannot loop forever.
    """
    if max_attempts is not None and max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    ensure_retry_schema(conn)
    current = conn.execute(
        "SELECT ancestor_depth, attempts, retry_kind, retry_fingerprint "
        "FROM ingestion_retries WHERE event_key=?",
        (key,),
    ).fetchone()
    same_retry = (
        current is not None
        and current["retry_kind"] == retry_kind
        and (
            retry_fingerprint is None
            or current["retry_fingerprint"] == retry_fingerprint
        )
    )
    if not same_retry:
        depth = min(RETRY_DEPTH_STEP * 2, MAX_RETRY_ANCESTOR_DEPTH)
        attempts = 1
    else:
        depth = min(
            int(current["ancestor_depth"]) + RETRY_DEPTH_STEP,
            MAX_RETRY_ANCESTOR_DEPTH,
        )
        attempts = int(current["attempts"]) + 1
    if max_attempts is not None and attempts >= max_attempts:
        conn.execute("DELETE FROM ingestion_retries WHERE event_key=?", (key,))
        return False
    conn.execute(
        """
        INSERT INTO ingestion_retries(
            event_key, source_identity, source_message_id, ancestor_depth, attempts,
            retry_kind, retry_fingerprint
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_key) DO UPDATE SET
            source_identity=excluded.source_identity,
            source_message_id=excluded.source_message_id,
            ancestor_depth=excluded.ancestor_depth,
            attempts=excluded.attempts,
            retry_kind=excluded.retry_kind,
            retry_fingerprint=excluded.retry_fingerprint,
            updated_at=datetime('now')
        """,
        (
            key,
            str(source_identity),
            int(source_message_id),
            depth,
            attempts,
            str(retry_kind),
            str(retry_fingerprint or ""),
        ),
    )
    return True


def get_ingestion_retries(conn, source_identity: str) -> list[dict]:
    """Return a bounded set of retries for one immutable, pseudonymous peer."""
    ensure_retry_schema(conn)
    rows = conn.execute(
        "SELECT event_key, source_message_id, ancestor_depth, attempts, retry_kind, "
        "retry_fingerprint "
        "FROM ingestion_retries WHERE source_identity=? "
        "ORDER BY updated_at, event_key LIMIT ?",
        (str(source_identity), MAX_RETRIES_PER_RUN),
    ).fetchall()
    return [dict(row) for row in rows]


def advance_unreturned_ingestion_retry(
    conn,
    spec: dict,
    source_identity: str,
    *,
    max_attempts: int,
) -> str:
    """CAS-advance a dispatched retry whose source message was not returned.

    The compare-and-swap predicates prevent a slow fetch from resurrecting a
    retry that another process already completed and cleared.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    key = str(spec["event_key"])
    attempts = int(spec["attempts"])
    retry_kind = str(spec.get("retry_kind") or "incomplete_context")
    retry_fingerprint = str(spec.get("retry_fingerprint") or "")
    source_message_id = int(spec["source_message_id"])
    predicates = (
        key,
        str(source_identity),
        source_message_id,
        attempts,
        retry_kind,
        retry_fingerprint,
    )
    exact_where = (
        "event_key=? AND source_identity=? AND source_message_id=? AND attempts=? "
        "AND retry_kind=? AND retry_fingerprint=?"
    )

    removed = conn.execute(
        f"DELETE FROM ingestion_retries WHERE {exact_where} "
        "AND NOT EXISTS (SELECT 1 FROM ingestion_events e "
        "WHERE e.event_key=ingestion_retries.event_key)",
        predicates,
    ).rowcount
    if removed:
        return "orphan_removed"

    removed = conn.execute(
        f"DELETE FROM ingestion_retries WHERE {exact_where} "
        "AND EXISTS (SELECT 1 FROM ingestion_events e "
        "WHERE e.event_key=ingestion_retries.event_key "
        "AND e.status NOT IN ('incomplete_context', 'retry_pending'))",
        predicates,
    ).rowcount
    if removed:
        return "stale_removed"

    next_attempt = attempts + 1
    if next_attempt >= max_attempts:
        removed = conn.execute(
            f"DELETE FROM ingestion_retries WHERE {exact_where} "
            "AND EXISTS (SELECT 1 FROM ingestion_events e "
            "WHERE e.event_key=ingestion_retries.event_key "
            "AND e.status IN ('incomplete_context', 'retry_pending'))",
            predicates,
        ).rowcount
        if not removed:
            return "stale"
        conn.execute(
            "UPDATE ingestion_events SET status='dead_letter', "
            "processed_at=datetime('now') WHERE event_key=? "
            "AND status IN ('incomplete_context', 'retry_pending')",
            (key,),
        )
        return "dead_letter"

    updated = conn.execute(
        "UPDATE ingestion_retries SET "
        "ancestor_depth=MIN(ancestor_depth + ?, ?), attempts=attempts + 1, "
        "updated_at=strftime('%Y-%m-%d %H:%M:%f', 'now') "
        f"WHERE {exact_where} "
        "AND EXISTS (SELECT 1 FROM ingestion_events e "
        "WHERE e.event_key=ingestion_retries.event_key "
        "AND e.status IN ('incomplete_context', 'retry_pending'))",
        (RETRY_DEPTH_STEP, MAX_RETRY_ANCESTOR_DEPTH, *predicates),
    ).rowcount
    return "queued" if updated else "stale"


def clear_ingestion_retry(conn, key: str) -> None:
    ensure_retry_schema(conn)
    conn.execute("DELETE FROM ingestion_retries WHERE event_key=?", (key,))


def _safe_source_text(value: object) -> str:
    text = unicodedata.normalize(
        "NFC",
        str(value or "").replace("\r\n", "\n").replace("\r", "\n"),
    ).strip()
    return "".join(
        character
        if character == "\n" or unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
        else "�"
        for character in text
    )


def _bounded_thread_snapshot(key: str, values: list[dict]) -> ThreadSnapshot:
    """Bound private replay storage; a limited snapshot must never be published."""
    marker_key = hashlib.sha256(
        f"telegram-intake-replay-limit-v1\0{key}".encode("utf-8")
    ).hexdigest()
    prior_markers = [item for item in values if item["message_key"] == marker_key]
    values = [item for item in values if item["message_key"] != marker_key]
    limited = bool(prior_markers)

    for item in values:
        text = item["text"]
        if len(text) > MAX_REPLAY_MESSAGE_CHARS:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            suffix = f"\n[message omitted sha256:{digest}]"
            item["text"] = text[: MAX_REPLAY_MESSAGE_CHARS - len(suffix)] + suffix
            limited = True

    needs_global_marker = (
        bool(prior_markers)
        or len(values) > MAX_REPLAY_MESSAGES
        or sum(len(item["text"]) for item in values) > MAX_REPLAY_CHARS
    )
    if needs_global_marker:
        marker_budget = 96
        kept: list[dict] = []
        kept_chars = 0
        for item in values:
            if len(kept) >= MAX_REPLAY_MESSAGES - 1:
                break
            if kept_chars + len(item["text"]) > MAX_REPLAY_CHARS - marker_budget:
                break
            kept.append(item)
            kept_chars += len(item["text"])
        omitted = values[len(kept) :] + prior_markers
        payload = json.dumps(
            omitted,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        marker_text = f"[replay omitted sha256:{digest}]"
        kept.append(
            {
                "message_key": marker_key,
                "source_ordinal": len(kept) + 1,
                "date_iso": "",
                "text": marker_text,
            }
        )
        values = kept
        limited = True

    for ordinal, item in enumerate(values, start=1):
        item["source_ordinal"] = ordinal
    return ThreadSnapshot(values, limit_exceeded=limited)


def merge_thread_snapshot(
    conn,
    key: str,
    source_identity: str,
    messages: Iterable[dict],
) -> list[dict]:
    """Merge current messages with the privacy-minimized local replay snapshot."""
    merged = {
        row["message_key"]: {
            "message_key": row["message_key"],
            "source_ordinal": row["source_ordinal"],
            "date_iso": row["occurred_at"] or "",
            "text": row["normalized_text"] or "",
        }
        for row in conn.execute(
            "SELECT message_key, source_ordinal, occurred_at, normalized_text "
            "FROM ingestion_thread_messages WHERE event_key=?",
            (key,),
        ).fetchall()
    }
    missing_ordinals = sorted(
        (item for item in merged.values() if item["source_ordinal"] is None),
        key=lambda item: (item["date_iso"], item["message_key"]),
    )
    assigned = [
        int(item["source_ordinal"])
        for item in merged.values()
        if item["source_ordinal"] is not None
    ]
    next_ordinal = max(assigned, default=0) + 1
    for item in missing_ordinals:
        item["source_ordinal"] = next_ordinal
        next_ordinal += 1

    ordered_messages = sorted(messages, key=lambda item: int(item["id"]))
    retry_replay = any(message.get("retry_event_key") for message in ordered_messages)
    retry_order: list[str] = []
    for message in ordered_messages:
        key_for_message = message_key(source_identity, int(message["id"]))
        if retry_replay:
            retry_order.append(key_for_message)
        normalized_text = _safe_source_text(message.get("text"))
        if key_for_message in merged:
            merged[key_for_message].update(
                date_iso=str(message.get("date_iso") or ""),
                text=normalized_text,
            )
        else:
            merged[key_for_message] = {
                "message_key": key_for_message,
                "source_ordinal": next_ordinal,
                "date_iso": str(message.get("date_iso") or ""),
                "text": normalized_text,
            }
            next_ordinal += 1
    if retry_replay:
        ordered_retry_keys = list(dict.fromkeys(retry_order))
        remaining_keys = [key for key in merged if key not in set(ordered_retry_keys)]
        for ordinal, message_key_value in enumerate(
            ordered_retry_keys + remaining_keys, start=1
        ):
            merged[message_key_value]["source_ordinal"] = ordinal
    return _bounded_thread_snapshot(
        key,
        sorted(
            merged.values(),
            key=lambda item: int(item["source_ordinal"]),
        ),
    )


def replace_thread_snapshot(conn, key: str, snapshot: Iterable[dict]) -> None:
    """Replace a thread snapshot inside the caller's case/event transaction."""
    conn.execute("DELETE FROM ingestion_thread_messages WHERE event_key=?", (key,))
    conn.executemany(
        "INSERT INTO ingestion_thread_messages"
        "(event_key, message_key, source_ordinal, occurred_at, normalized_text) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (
                key,
                item["message_key"],
                int(item["source_ordinal"]),
                str(item.get("date_iso") or ""),
                str(item.get("text") or ""),
            )
            for item in snapshot
        ],
    )


@contextmanager
def _state_file_lock():
    """Serialize checkpoint access across threads and local processes."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _STATE_THREAD_LOCK:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_bool,
                ctypes.c_wchar_p,
            ]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
            kernel32.ReleaseMutex.restype = ctypes.c_bool
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            mutex_digest = hashlib.sha256(
                os.path.normcase(
                    str(STATE_PATH.expanduser().resolve(strict=False))
                ).encode("utf-8")
            ).hexdigest()
            handle = kernel32.CreateMutexW(
                None,
                False,
                f"Local\\BIKnowledgeCopilotCheckpoint-{mutex_digest}",
            )
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            wait_result = kernel32.WaitForSingleObject(
                handle, int(STATE_LOCK_TIMEOUT_SECONDS * 1_000)
            )
            acquired = wait_result in {0x00000000, 0x00000080}
            if not acquired:
                kernel32.CloseHandle(handle)
                if wait_result == 0x00000102:
                    raise TimeoutError("timed out acquiring Telegram checkpoint lock")
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                kernel32.ReleaseMutex(handle)
                kernel32.CloseHandle(handle)
        else:
            import fcntl

            lock_path = STATE_PATH.with_name(f".{STATE_PATH.name}.lock")
            with lock_path.open("a+b") as handle:
                deadline = time.monotonic() + STATE_LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        fcntl.flock(
                            handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                "timed out acquiring Telegram checkpoint lock"
                            )
                        time.sleep(0.01)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_state_unlocked() -> dict:
    if not STATE_PATH.exists():
        return {}
    data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Telegram intake state must contain a JSON object")
    return data


def _read_state() -> dict:
    with _state_file_lock():
        return _read_state_unlocked()


def _replace_state_file(temp_path: Path) -> None:
    """Atomically install a checkpoint, tolerating transient Windows sharing locks."""
    deadline = time.monotonic() + STATE_REPLACE_TIMEOUT_SECONDS
    delay = 0.005
    while True:
        try:
            os.replace(temp_path, STATE_PATH)
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


def get_last_id(chat_id: str) -> int | None:
    """Вернуть последний обработанный message ID для данного чата."""
    data = _read_state()
    value = data.get(_chat_key(chat_id), data.get(str(chat_id)))  # legacy raw-key fallback
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Telegram intake checkpoint must be a non-negative integer")
    return value


def set_last_id(chat_id: str, msg_id: int) -> int:
    """Atomically advance a checkpoint; an explicit backfill cannot regress it."""
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id < 0:
        raise ValueError("Telegram intake checkpoint must be a non-negative integer")

    with _state_file_lock():
        data = _read_state_unlocked()
        key = _chat_key(chat_id)
        legacy_key = str(chat_id)
        previous = data.get(key, data.get(legacy_key))
        if previous is not None and (
            isinstance(previous, bool) or not isinstance(previous, int) or previous < 0
        ):
            raise ValueError("Telegram intake checkpoint must be a non-negative integer")
        stored = max(previous or 0, msg_id)
        data[key] = stored
        data.pop(legacy_key, None)

        temp_path = STATE_PATH.with_name(
            f".{STATE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temp_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            _replace_state_file(temp_path)
        finally:
            if temp_path.exists():
                temp_path.unlink()
        return stored
