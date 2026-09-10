"""Telegram PIX BI KB intake pipeline.

Запуск:
    .venv\\Scripts\\python.exe tools/telegram_intake.py --chat <chat_id> [options]

Флаги:
    --chat CHAT     ID или username чата Telegram (обязательный)
    --limit N       Максимум сообщений за один запуск (default: 50)
    --since MSG_ID  Начать с этого ID сообщения (default: из state.json)
    --dry-run       Показать кандидатов без вставки в DB
    --auto          Пропустить ручное ревью (автоодобрение всех кейсов LLM)
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INTAKE_DB_PATH = ROOT / "intake_kb.db"
sys.path.insert(0, str(ROOT))

from app.db import get_connection, init_db, retire_case
from app.llm.ollama_client import (
    OllamaConfigurationError,
    PrivateModelRecipientError,
    normalize_ollama_base,
    require_private_model_recipient,
)
from tools.migrate_json_to_db import upsert_case
from tools.intake.state import (
    advance_unreturned_ingestion_retry,
    checkpoint_scope_key,
    clear_ingestion_retry,
    content_fingerprint,
    ensure_retry_schema,
    event_key,
    get_ingestion_event,
    get_ingestion_retries,
    get_last_id,
    MAX_ANCESTOR_RETRY_ATTEMPTS,
    MAX_TRANSIENT_RETRY_ATTEMPTS,
    merge_thread_snapshot,
    queue_ingestion_retry,
    record_ingestion_event,
    replace_thread_snapshot,
    set_last_id,
)
from tools.intake.fetcher import MAX_FETCH_LIMIT, fetch_messages, group_threads
from tools.intake.extractor import (
    DEFAULT_EXTRACTOR_OLLAMA_URL,
    MAX_MODEL_INPUT_CHARS,
    extract_draft,
    is_candidate,
    next_case_id,
    normalize_draft,
)
from tools.intake.reviewer import review_draft

MAX_INTAKE_BATCH_SIZE = MAX_FETCH_LIMIT


class RetryableIntakeError(RuntimeError):
    """Explicit wrapper for a temporary dependency failure during intake."""


def _retryable_http_status(status_code: int) -> bool:
    return status_code in {408, 425, 429, 500, 502, 503, 504}


def _is_retryable_failure(exc: Exception) -> bool:
    """Classify only infrastructure failures that may succeed unchanged later."""
    if isinstance(exc, RetryableIntakeError):
        return True
    if isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            httpx.ProxyError,
        ),
    ):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        return response is not None and _retryable_http_status(response.status_code)
    return False


def build_case(
    draft: dict,
    msg: dict,
    conn,
    include_source_provenance: bool = False,
    case_id: str | None = None,
) -> dict:
    """Build a normalized record; direct message provenance is opt-in."""
    draft = normalize_draft(draft)
    source_ref = msg.get("url", "") if include_source_provenance else "local://telegram-intake/redacted"
    extra = {
        "sections": {
            "problem": draft.get("problem", ""),
            "solution": draft.get("solution", ""),
            "risks": draft.get("risks", ""),
        },
        "example": draft.get("example", ""),
        "provenance_redacted": not include_source_provenance,
    }
    if include_source_provenance:
        extra["from_telegram_msg_id"] = msg["id"]
    return {
        "id": case_id or next_case_id(conn),
        "title": draft["title"],
        "problem": draft.get("problem", ""),
        "solution": draft.get("solution", ""),
        "example": draft.get("example", ""),
        "qv_analog": draft.get("qv_analog", ""),
        "version_notes": draft.get("version_notes", ""),
        "confidence": draft.get("confidence", "likely"),
        "source_type": "community_case",
        "source_category": "public_telegram_community",
        "source_url": source_ref,
        "ref": source_ref,
        "extra": extra,
    }


def _configure_utf8_stdio() -> None:
    """Make Cyrillic, box-drawing characters, and emoji safe on Windows consoles."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _collapse_thread(thread: list[dict], known_ids: set[int] | None = None) -> dict:
    """Build chronological extraction input while retaining transient thread metadata."""
    ordered = sorted(thread, key=lambda message: int(message["id"]))
    known_ids = known_ids or {int(message["id"]) for message in ordered}
    text = "\n\n".join(str(message.get("text") or "") for message in ordered if message.get("text"))
    root = ordered[0]
    source_messages = [message for message in ordered if not message.get("context_only", False)]
    declared_roots = {
        int(message["thread_root_id"])
        for message in ordered
        if isinstance(message.get("thread_root_id"), int)
    }
    retry_keys = {
        str(message["retry_event_key"])
        for message in ordered
        if message.get("retry_event_key")
    }
    context_complete = all(
        not isinstance(message.get("reply_to_id"), int)
        or message["reply_to_id"] in known_ids
        for message in ordered
    ) and all(root_id in known_ids for root_id in declared_roots)
    if len(declared_roots) > 1 or len(retry_keys) > 1:
        context_complete = False
    return {
        **root,
        "text": text,
        "model_input_too_large": len(text) > MAX_MODEL_INPUT_CHARS,
        "thread_size": len(ordered),
        "thread_messages": ordered,
        "source_messages": source_messages,
        "context_complete": context_complete,
        "event_root_id": next(iter(declared_roots), int(root["id"])),
        "retry_event_key": next(iter(retry_keys), None),
        "retry_source_message_id": next(
            (
                int(message["retry_source_message_id"])
                for message in ordered
                if isinstance(message.get("retry_source_message_id"), int)
            ),
            None,
        ),
    }


def _record_disposition(
    conn,
    key: str,
    fingerprint: str,
    status: str,
    snapshot: list[dict],
    case_id=None,
    retry_source_identity: str | None = None,
    retry_source_message_id: int | None = None,
    *,
    retire_previous: bool = False,
) -> str:
    """Persist a disposition while preserving the last approved case by default.

    Retirement is a separate, explicit action reserved for a human review rejection.
    Automated filters, incomplete input, and quarantine must not revoke reviewed
    knowledge before a replacement revision has passed the publication gate.
    """
    if retire_previous:
        if status != "rejected":
            raise ValueError(
                "only an explicit human-review rejection may retire the previous case"
            )
        retire_case(conn, case_id)
    record_ingestion_event(conn, key, fingerprint, status, case_id)
    replace_thread_snapshot(conn, key, snapshot)
    if retry_source_identity is not None and retry_source_message_id is not None:
        queued = queue_ingestion_retry(
            conn,
            key,
            retry_source_identity,
            retry_source_message_id,
            retry_kind="incomplete_context",
            max_attempts=MAX_ANCESTOR_RETRY_ATTEMPTS,
        )
        if not queued:
            status = "dead_letter"
            record_ingestion_event(conn, key, fingerprint, status, case_id)
            clear_ingestion_retry(conn, key)
    else:
        clear_ingestion_retry(conn, key)
    conn.commit()
    return status


def _record_transient_failure(
    conn,
    key: str,
    fingerprint: str,
    snapshot: list[dict],
    case_id: str | None,
    source_identity: str,
    source_message_id: int | None,
) -> str:
    """Persist a bounded retry without retiring the last published case.

    The Telegram checkpoint may advance after this transaction: the retry queue
    independently asks the fetcher to replay the source thread on the next run.
    """
    record_ingestion_event(conn, key, fingerprint, "retry_pending", case_id)
    replace_thread_snapshot(conn, key, snapshot)
    queued = False
    if source_message_id is not None:
        queued = queue_ingestion_retry(
            conn,
            key,
            source_identity,
            source_message_id,
            retry_kind="extractor_transient",
            retry_fingerprint=fingerprint,
            max_attempts=MAX_TRANSIENT_RETRY_ATTEMPTS,
        )
    if not queued:
        record_ingestion_event(conn, key, fingerprint, "dead_letter", case_id)
        clear_ingestion_retry(conn, key)
    conn.commit()
    return "retry_pending" if queued else "dead_letter"


def _advance_unreturned_retries(
    conn,
    source_identity: str,
    dispatched: list[dict],
    returned_keys: set[str],
) -> tuple[int, int]:
    """Advance retry budgets when Telegram no longer returns the source message."""
    advanced = 0
    dead_lettered = 0
    inspected = False
    for spec in dispatched:
        key = str(spec["event_key"])
        if key in returned_keys:
            continue
        inspected = True
        retry_kind = str(spec.get("retry_kind") or "incomplete_context")
        max_attempts = (
            MAX_TRANSIENT_RETRY_ATTEMPTS
            if retry_kind == "extractor_transient"
            else MAX_ANCESTOR_RETRY_ATTEMPTS
        )
        outcome = advance_unreturned_ingestion_retry(
            conn,
            spec,
            source_identity,
            max_attempts=max_attempts,
        )
        if outcome in {"queued", "dead_letter", "orphan_removed", "stale_removed"}:
            advanced += 1
        if outcome == "dead_letter":
            dead_lettered += 1
    if inspected:
        conn.commit()
    return advanced, dead_lettered


def _source_identity(messages: list[dict]) -> str:
    """Require the fetcher's pseudonymous immutable Telegram peer identity."""
    batch_identity = getattr(messages, "source_identity", "")
    identities = {
        str(message.get("source_identity") or "")
        for message in messages
        if message.get("source_identity")
    }
    if batch_identity:
        identities.add(str(batch_identity))
    if len(identities) > 1:
        raise ValueError("Fetched messages contain multiple Telegram peer identities")
    if not identities:
        raise ValueError("Fetcher did not provide an immutable Telegram peer identity")
    return next(iter(identities))


def _invalidate_persisted_enrichment(conn, case_id: str | None) -> bool:
    """Clear stale source-derived enrichment in the current transaction."""
    if not case_id:
        return False
    changed = conn.execute(
        "UPDATE cases SET context_summary='', tags='[]', affects_versions='[]', "
        "fixed_in_version=NULL, embedding=NULL WHERE id=?",
        (case_id,),
    ).rowcount > 0
    conn.execute(
        "DELETE FROM case_similarities WHERE case_id=? OR related_id=?",
        (case_id, case_id),
    )
    return changed


def run(args: argparse.Namespace) -> int:
    if (
        isinstance(args.limit, bool)
        or not isinstance(args.limit, int)
        or not 1 <= args.limit <= MAX_INTAKE_BATCH_SIZE
    ):
        raise ValueError(
            f"limit must be between 1 and {MAX_INTAKE_BATCH_SIZE}"
        )
    requested_min_id = args.since if args.since is not None else 0
    db_path = Path(getattr(args, "db", DEFAULT_INTAKE_DB_PATH)).expanduser()
    ollama_url: str | None = None

    # Dry-run never sends model payloads. A real intake run fails before user
    # confirmation, Telegram fetch, DB creation, or checkpoint movement when
    # the private model recipient has not been explicitly approved.
    if not args.dry_run:
        try:
            ollama_url = normalize_ollama_base(
                getattr(args, "ollama_url", DEFAULT_EXTRACTOR_OLLAMA_URL)
            )
        except OllamaConfigurationError:
            raise ValueError("invalid Ollama endpoint configuration") from None
        require_private_model_recipient(ollama_url)

    if not args.dry_run:
        cursor_label = (
            str(args.since)
            if args.since is not None
            else "checkpoint resolved from immutable peer"
        )
        confirm = input(
            f"\nЗагрузить до {args.limit} сообщений из выбранного Telegram-источника "
            f"(cursor={cursor_label})?\n"
            f"Запись будет произведена в приватную БД '{db_path}'. [y/N] "
        )
        if confirm.strip().lower() != "y":
            print("Отменено.")
            return 0

    def _resolve_cursor(immutable_source_identity: str) -> int:
        if args.since is not None:
            return args.since
        scoped_key = checkpoint_scope_key(immutable_source_identity, db_path)
        return get_last_id(scoped_key) or 0

    retry_conn = None
    dispatched_retries: dict[str, list[dict]] = {}
    if not args.dry_run:
        init_db(path=db_path)
        retry_conn = get_connection(path=db_path)
        ensure_retry_schema(retry_conn)
        retry_conn.commit()

    print(f"Загружаю сообщения из выбранного Telegram-источника (limit={args.limit})...")
    fetch_options = {
        "limit": args.limit,
        "min_id": requested_min_id,
        "reverse": True,
        "cursor_resolver": _resolve_cursor,
    }
    if retry_conn is not None:
        def _resolve_retries(identity: str) -> list[dict]:
            retries = get_ingestion_retries(retry_conn, identity)
            dispatched_retries[identity] = retries
            return retries

        fetch_options["retry_resolver"] = _resolve_retries
    try:
        messages = fetch_messages(args.chat, **fetch_options)
    finally:
        if retry_conn is not None:
            retry_conn.close()
    source_identity = _source_identity(messages)
    fetched_min_id = getattr(messages, "min_id", None)
    min_id = int(
        _resolve_cursor(source_identity) if fetched_min_id is None else fetched_min_id
    )
    page_messages = [
        message
        for message in messages
        if not message.get("context_only", False) and not message.get("retry_event_key")
    ]
    high_watermark = max((int(message["id"]) for message in page_messages), default=min_id)
    context_count = len(messages) - len(page_messages)
    context_note = f" (+{context_count} сообщений контекста)" if context_count else ""
    print(f"Получено сообщений: {len(page_messages)}{context_note}")

    threads = group_threads(messages)
    print(f"Тредов после группировки: {len(threads)}")

    thread_msgs = [
        _collapse_thread(thread, {int(message["id"]) for message in thread})
        for thread in threads
        if any(not message.get("context_only", False) for message in thread)
    ]
    preview_candidates = [
        message
        for message in thread_msgs
        if message["context_complete"]
        and not message["model_input_too_large"]
        and is_candidate(message["text"])
    ]
    incomplete = sum(not message["context_complete"] for message in thread_msgs)
    if incomplete:
        print(f"Тредов без доступного родительского контекста: {incomplete}; они не публикуются.")

    if args.dry_run:
        print(f"Кандидатов после ключевых слов: {len(preview_candidates)}")
        for index, m in enumerate(preview_candidates, start=1):
            size = m.get("thread_size", 1)
            label = f"тред {size} сообщ." if size > 1 else "одиночное"
            print(f"  Кандидат {index}: {label}; символов={len(m['text'])}")
        return 0

    assert ollama_url is not None

    conn = get_connection(path=db_path)
    returned_retry_keys = {
        str(message["retry_event_key"])
        for message in messages
        if message.get("retry_event_key")
    }
    advanced_missing, dead_lettered_missing = _advance_unreturned_retries(
        conn,
        source_identity,
        dispatched_retries.get(source_identity, []),
        returned_retry_keys,
    )
    if advanced_missing:
        print(
            "Повторов без доступного исходного сообщения: "
            f"{advanced_missing}; terminal dead letter: {dead_lettered_missing}."
        )
    inserted = 0
    updated = 0
    already_processed = 0
    candidate_count = 0
    try:
        for msg in thread_msgs:
            key = msg.get("retry_event_key") or event_key(
                source_identity, int(msg["event_root_id"])
            )
            snapshot = merge_thread_snapshot(
                conn,
                key,
                source_identity,
                msg["thread_messages"],
            )
            fingerprint = content_fingerprint(snapshot)
            previous = get_ingestion_event(conn, key)
            if (
                previous is not None
                and previous["content_fingerprint"] == fingerprint
                and previous["status"] not in {"incomplete_context", "retry_pending"}
            ):
                already_processed += 1
                continue

            previous_case_id = previous["case_id"] if previous is not None else None
            if getattr(snapshot, "limit_exceeded", False) or msg["model_input_too_large"]:
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "quarantined",
                    snapshot,
                    previous_case_id,
                )
                print(f"  → Карантин {key[:12]}: превышен лимит контекста.")
                continue
            if not msg["context_complete"]:
                retry_message_id = msg.get("retry_source_message_id")
                if retry_message_id is None and msg["source_messages"]:
                    retry_message_id = int(msg["source_messages"][-1]["id"])
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "incomplete_context",
                    snapshot,
                    previous_case_id,
                    source_identity if retry_message_id is not None else None,
                    retry_message_id,
                )
                continue
            msg = {
                **msg,
                "text": "\n\n".join(
                    item["text"] for item in snapshot if item.get("text")
                ),
                "thread_size": len(snapshot),
            }
            if not is_candidate(msg["text"]):
                _record_disposition(
                    conn, key, fingerprint, "off_topic", snapshot, previous_case_id
                )
                continue
            candidate_count += 1

            size = msg.get("thread_size", 1)
            label = f"тред {size} сообщ." if size > 1 else "одиночное"
            print(f"\n── Кандидат {key[:12]} [{label}] ──")
            try:
                draft = extract_draft(msg, ollama_url=ollama_url)
            except Exception as exc:
                conn.rollback()
                if _is_retryable_failure(exc):
                    retry_message_id = msg.get("retry_source_message_id")
                    if retry_message_id is None and msg["source_messages"]:
                        retry_message_id = int(msg["source_messages"][-1]["id"])
                    retry_status = _record_transient_failure(
                        conn,
                        key,
                        fingerprint,
                        snapshot,
                        previous_case_id,
                        source_identity,
                        retry_message_id,
                    )
                    if retry_status == "retry_pending":
                        print("  → Временный сбой извлечения; повтор сохранён в очереди.")
                    else:
                        print("  → Повторы исчерпаны; событие помещено в dead letter.")
                else:
                    _record_disposition(
                        conn,
                        key,
                        fingerprint,
                        "quarantined",
                        snapshot,
                        previous_case_id,
                    )
                    print(f"  → Карантин: {type(exc).__name__}.")
                continue
            if draft is None:
                print("  → LLM: не кейс, пропускаем.")
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "extraction_none",
                    snapshot,
                    previous_case_id,
                )
                continue
            try:
                approved = review_draft(draft, auto=args.auto)
            except Exception as exc:
                conn.rollback()
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "quarantined",
                    snapshot,
                    previous_case_id,
                )
                print(f"  → Карантин: {type(exc).__name__}.")
                continue
            if approved is None:
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "rejected",
                    snapshot,
                    previous_case_id,
                    retire_previous=True,
                )
                continue
            try:
                case = build_case(
                    approved,
                    msg,
                    conn,
                    include_source_provenance=args.include_source_provenance,
                    case_id=previous_case_id,
                )
            except Exception as exc:
                conn.rollback()
                _record_disposition(
                    conn,
                    key,
                    fingerprint,
                    "quarantined",
                    snapshot,
                    previous_case_id,
                )
                print(f"  → Карантин: {type(exc).__name__}.")
                continue
            try:
                enrichment_invalidated = _invalidate_persisted_enrichment(
                    conn, previous_case_id
                )
                write_status = upsert_case(conn, case)
                if enrichment_invalidated and write_status == "unchanged":
                    write_status = "updated"
                record_ingestion_event(conn, key, fingerprint, "published", case["id"])
                replace_thread_snapshot(conn, key, snapshot)
                clear_ingestion_retry(conn, key)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

            if write_status == "inserted":
                inserted += 1
                verb = "Вставлен"
            elif write_status == "updated":
                updated += 1
                verb = "Обновлён"
            else:
                verb = "Без изменений"
            print(f"  → {verb}: {case['id']}")
    finally:
        conn.close()

    stored_id = set_last_id(
        checkpoint_scope_key(source_identity, db_path), high_watermark
    )
    if stored_id > 0:
        print("Прогресс выбранного Telegram-источника сохранён.")

    print(
        f"\nГотово: {inserted} вставлено, {updated} обновлено, "
        f"{already_processed} уже обработано; кандидатов: {candidate_count}."
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Telegram → PIX BI KB intake pipeline")
    p.add_argument("--chat", required=True, help="Chat ID или @username")
    p.add_argument("--limit", type=int, default=50, help="Max сообщений за запуск")
    p.add_argument("--since", type=int, default=None, help="Начать с message ID")
    p.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_INTAKE_DB_PATH,
        help="Приватная SQLite БД intake (default: ROOT/intake_kb.db)",
    )
    p.add_argument("--dry-run", action="store_true", help="Показать кандидатов без записи")
    p.add_argument("--auto", action="store_true", help="Автоодобрение без ревью")
    p.add_argument(
        "--include-source-provenance",
        action="store_true",
        help="Сохранить direct message URL/ID только в приватной локальной KB",
    )
    p.add_argument(
        "--ollama-url",
        default=DEFAULT_EXTRACTOR_OLLAMA_URL,
        help="Trusted Ollama base URL (default: OLLAMA_URL or loopback)",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    _configure_utf8_stdio()
    p = _build_parser()
    args = p.parse_args(argv)
    try:
        result = run(args)
    except (PrivateModelRecipientError, ValueError) as exc:
        p.error(str(exc))
    sys.exit(result)


if __name__ == "__main__":
    main()
