"""Resumable metadata, embedding, and similarity enrichment for the private KB.

The command processes published cases with missing metadata or embeddings. Temporary
model-service failures are retried on later runs with a bounded attempt budget;
deterministic-invalid responses are quarantined for review.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import unicodedata
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INTAKE_DB_PATH = ROOT / "intake_kb.db"
DEFAULT_OLLAMA_URL = os.environ.get(
    "OLLAMA_URL", "http://127.0.0.1:11434"
)
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import httpx
from app.db import get_connection
from app.httpx_transport import (
    BoundedHTTPRequestError,
    BoundedHTTPResponseInvalid,
    BoundedHTTPResponseTooLarge,
    loads_strict_json,
    post_json_bounded,
)
from app.llm.ollama_client import (
    OllamaConfigurationError,
    PrivateModelRecipientError,
    normalize_ollama_base,
    require_private_model_recipient,
)
from app.retrieval.embedder import EMBED_DIM, EMBED_MODEL

_LLM_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:14b")
_LLM_TIMEOUT = 90.0
_MAX_INPUT_CHARS = 32_000
_MAX_RESPONSE_CHARS = 16_000
_MAX_OUTPUT_TOKENS = 1_024
_MAX_LLM_ENVELOPE_BYTES = 128 * 1024
_EMBED_TIMEOUT = 10.0
_MAX_EMBED_ENVELOPE_BYTES = 64 * 1024
MAX_TRANSIENT_ENRICHMENT_ATTEMPTS = 3
_META_FIELDS = {
    "context_summary",
    "tags",
    "affects_versions",
    "fixed_in_version",
}

_PROMPT = (
    "Проанализируй кейс миграции BI и верни JSON (только JSON, без markdown).\n\n"
    "Поля JSON:\n"
    '- "context_summary": строка 2-3 предложения — краткий контекст кейса для поиска\n'
    '- "tags": список строк — компоненты PIX BI, тип ошибки, технология (3-6 тегов)\n'
    '- "affects_versions": список строк — версии PIX BI ("1.33", "1.34"), [] если неизвестно\n'
    '- "fixed_in_version": строка или null — версия где исправлено\n\n'
    "Кейс:\nНазвание: {title}\nПроблема: {problem}\nРешение: {solution}\nЗаметки: {version_notes}"
)


class EnrichmentValidationError(ValueError):
    """Model metadata does not satisfy the closed enrichment contract."""


class RetryableEnrichmentError(RuntimeError):
    """A temporary dependency failure that may succeed with unchanged input."""


class EmbeddingValidationError(ValueError):
    """Embedding response or local request configuration is deterministic-invalid."""


def _retryable_http_status(status_code: int) -> bool:
    return status_code in {408, 425, 429, 500, 502, 503, 504}


def _is_retryable_failure(exc: Exception) -> bool:
    if isinstance(exc, RetryableEnrichmentError):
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


def _call_embedding(
    text: str,
    ollama_url: str = DEFAULT_OLLAMA_URL,
) -> bytes:
    """Call Ollama embedding API without erasing typed failure semantics."""
    try:
        base_url = normalize_ollama_base(ollama_url)
    except OllamaConfigurationError:
        raise EmbeddingValidationError(
            "embedding request configuration is invalid"
        ) from None
    payload = {"model": EMBED_MODEL, "prompt": text}
    try:
        require_private_model_recipient(base_url)
    except PrivateModelRecipientError:
        raise EmbeddingValidationError(
            "embedding request configuration is invalid"
        ) from None
    try:
        envelope = post_json_bounded(
            base_url + "/api/embeddings",
            json_payload=payload,
            timeout=_EMBED_TIMEOUT,
            max_response_bytes=_MAX_EMBED_ENVELOPE_BYTES,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and _retryable_http_status(
            exc.response.status_code
        ):
            raise RetryableEnrichmentError(
                "embedding service returned retryable HTTP status"
            ) from exc
        raise EmbeddingValidationError(
            "embedding service returned non-retryable HTTP status"
        ) from exc
    except (
        httpx.TimeoutException,
        httpx.NetworkError,
        httpx.RemoteProtocolError,
        httpx.ProxyError,
    ) as exc:
        raise RetryableEnrichmentError(
            "embedding service transport failure"
        ) from exc
    except httpx.HTTPError as exc:
        raise EmbeddingValidationError(
            "embedding request configuration is invalid"
        ) from exc
    except BoundedHTTPRequestError:
        raise EmbeddingValidationError(
            "embedding request configuration is invalid"
        ) from None
    except (BoundedHTTPResponseInvalid, BoundedHTTPResponseTooLarge):
        raise EmbeddingValidationError("embedding response is not valid JSON") from None
    if not isinstance(envelope, Mapping):
        raise EmbeddingValidationError("embedding response must be a mapping")
    vector = envelope.get("embedding")
    if not isinstance(vector, list) or len(vector) != EMBED_DIM:
        raise EmbeddingValidationError("embedding vector has an invalid dimension")
    normalized: list[float] = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EmbeddingValidationError("embedding vector must be numeric")
        number = float(value)
        if not math.isfinite(number):
            raise EmbeddingValidationError("embedding vector must be finite")
        normalized.append(number)
    import numpy as np

    with np.errstate(over="ignore", invalid="ignore"):
        array = np.asarray(normalized, dtype=np.float32)
    if not np.isfinite(array).all():
        raise EmbeddingValidationError(
            "embedding vector must remain finite in float32"
        )
    return array.tobytes()


def _normalized_scalar(
    value: object,
    field: str,
    max_length: int,
    *,
    allow_empty: bool = False,
    allow_newlines: bool = True,
) -> str:
    if not isinstance(value, str):
        raise EnrichmentValidationError(f"{field} must be a string")
    text = unicodedata.normalize(
        "NFC", value.replace("\r\n", "\n").replace("\r", "\n")
    ).strip()
    if not allow_empty and not text:
        raise EnrichmentValidationError(f"{field} must not be empty")
    if len(text) > max_length:
        raise EnrichmentValidationError(f"{field} exceeds its length limit")
    if not allow_newlines and "\n" in text:
        raise EnrichmentValidationError(f"{field} must be one line")
    for character in text:
        if character != "\n" and unicodedata.category(character) in {"Cc", "Cf", "Cs"}:
            raise EnrichmentValidationError(f"{field} contains an unsafe control character")
    return text


def validate_enrichment(value: Mapping[str, object]) -> dict:
    """Return normalized metadata only when every closed-schema rule passes."""
    if not isinstance(value, Mapping):
        raise EnrichmentValidationError("enrichment output must be a mapping")
    if set(value.keys()) != _META_FIELDS:
        raise EnrichmentValidationError("enrichment keys do not match the closed schema")

    context_summary = _normalized_scalar(
        value["context_summary"], "context_summary", 4_000
    )
    normalized_lists: dict[str, list[str]] = {}
    for field, limit, item_limit in (
        ("tags", 12, 80),
        ("affects_versions", 32, 64),
    ):
        raw_values = value[field]
        if not isinstance(raw_values, list) or len(raw_values) > limit:
            raise EnrichmentValidationError(f"{field} must be a bounded list")
        normalized_lists[field] = [
            _normalized_scalar(item, field, item_limit, allow_newlines=False)
            for item in raw_values
        ]

    fixed_raw = value["fixed_in_version"]
    if fixed_raw is None:
        fixed_in_version = None
    else:
        fixed_in_version = _normalized_scalar(
            fixed_raw,
            "fixed_in_version",
            64,
            allow_empty=True,
            allow_newlines=False,
        ) or None
    total = len(context_summary) + sum(
        len(item) for values in normalized_lists.values() for item in values
    ) + len(fixed_in_version or "")
    if total > 8_000:
        raise EnrichmentValidationError("enrichment output exceeds the total size limit")
    return {
        "context_summary": context_summary,
        "tags": normalized_lists["tags"],
        "affects_versions": normalized_lists["affects_versions"],
        "fixed_in_version": fixed_in_version,
    }


def _source_fingerprint(
    case: dict,
    *,
    failure_stage: str = "metadata",
    ollama_url: str = DEFAULT_OLLAMA_URL,
) -> str:
    """Fingerprint source plus the dependency configuration for one stage.

    A model or endpoint correction must make a previously deterministic-invalid
    or exhausted row eligible again, without resetting the unrelated stage.
    """
    if failure_stage == "metadata":
        model = _LLM_MODEL
    elif failure_stage == "embedding":
        model = EMBED_MODEL
    else:
        raise ValueError("unknown enrichment failure stage")
    payload = {
        field: str(case.get(field) or "")
        for field in ("title", "problem", "solution", "version_notes")
    }
    payload["dependency"] = {
        "stage": failure_stage,
        "model": model,
        "ollama_url": str(ollama_url).strip().rstrip("/"),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _ensure_quarantine_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS enrichment_quarantine (
            case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
            source_fingerprint TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            failure_class TEXT NOT NULL DEFAULT 'deterministic',
            failure_stage TEXT NOT NULL DEFAULT 'metadata',
            attempts INTEGER NOT NULL DEFAULT 1,
            quarantined_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(enrichment_quarantine)").fetchall()
    }
    if "failure_class" not in columns:
        conn.execute(
            "ALTER TABLE enrichment_quarantine ADD COLUMN failure_class TEXT NOT NULL "
            "DEFAULT 'deterministic'"
        )
    if "attempts" not in columns:
        conn.execute(
            "ALTER TABLE enrichment_quarantine ADD COLUMN attempts INTEGER NOT NULL "
            "DEFAULT 1"
        )
    if "failure_stage" not in columns:
        conn.execute(
            "ALTER TABLE enrichment_quarantine ADD COLUMN failure_stage TEXT NOT NULL "
            "DEFAULT 'metadata'"
        )


def _quarantine(
    conn,
    case_id: str,
    fingerprint: str,
    reason_code: str,
    *,
    failure_class: str = "deterministic",
    failure_stage: str = "metadata",
    attempts: int = 1,
) -> None:
    _ensure_quarantine_schema(conn)
    conn.execute(
        """
        INSERT INTO enrichment_quarantine(
            case_id, source_fingerprint, reason_code, failure_class, failure_stage,
            attempts
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(case_id) DO UPDATE SET
            source_fingerprint=excluded.source_fingerprint,
            reason_code=excluded.reason_code,
            failure_class=excluded.failure_class,
            failure_stage=excluded.failure_stage,
            attempts=excluded.attempts,
            quarantined_at=datetime('now')
        """,
        (
            case_id,
            fingerprint,
            reason_code,
            failure_class,
            failure_stage,
            int(attempts),
        ),
    )


def _record_transient_failure(
    conn,
    case_id: str,
    fingerprint: str,
    *,
    failure_stage: str = "metadata",
) -> str:
    """Increment a durable retry counter and dead-letter at the fixed limit."""
    _ensure_quarantine_schema(conn)
    current = conn.execute(
        "SELECT source_fingerprint, failure_class, failure_stage, attempts "
        "FROM enrichment_quarantine WHERE case_id=?",
        (case_id,),
    ).fetchone()
    attempts = (
        int(current["attempts"]) + 1
        if current is not None
        and current["source_fingerprint"] == fingerprint
        and current["failure_class"] == "transient"
        and current["failure_stage"] == failure_stage
        else 1
    )
    failure_class = (
        "dead_letter"
        if attempts >= MAX_TRANSIENT_ENRICHMENT_ATTEMPTS
        else "transient"
    )
    reason_code = (
        "transient_retry_exhausted"
        if failure_class == "dead_letter"
        else "transient_dependency_error"
    )
    _quarantine(
        conn,
        case_id,
        fingerprint,
        reason_code,
        failure_class=failure_class,
        failure_stage=failure_stage,
        attempts=attempts,
    )
    return failure_class


def _call_llm(case: dict, ollama_url: str = DEFAULT_OLLAMA_URL) -> dict | None:
    try:
        base_url = normalize_ollama_base(ollama_url)
    except OllamaConfigurationError:
        return None
    prompt = _PROMPT.format(
        title=case["title"],
        problem=case.get("problem") or "",
        solution=case.get("solution") or "",
        version_notes=case.get("version_notes") or "",
    )
    if len(prompt) > _MAX_INPUT_CHARS:
        return None
    payload = {
        "model": _LLM_MODEL,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": _MAX_OUTPUT_TOKENS},
    }
    try:
        require_private_model_recipient(base_url)
    except PrivateModelRecipientError:
        return None
    try:
        envelope = post_json_bounded(
            base_url + "/api/generate",
            json_payload=payload,
            timeout=_LLM_TIMEOUT,
            max_response_bytes=_MAX_LLM_ENVELOPE_BYTES,
        )
        if not isinstance(envelope, Mapping):
            return None
        if envelope.get("done") is not True:
            return None
        raw_text = envelope.get("response")
        if not isinstance(raw_text, str) or len(raw_text) > _MAX_RESPONSE_CHARS:
            return None
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            end = next((i for i in range(len(lines) - 1, 0, -1) if lines[i].startswith("```")), len(lines))
            text = "\n".join(lines[1:end])
        return validate_enrichment(loads_strict_json(text))
    except httpx.HTTPStatusError as exc:
        if exc.response is not None and _retryable_http_status(
            exc.response.status_code
        ):
            raise RetryableEnrichmentError("model service returned retryable HTTP status") from exc
        return None
    except (
        httpx.TimeoutException,
        httpx.NetworkError,
        httpx.RemoteProtocolError,
        httpx.ProxyError,
    ) as exc:
        raise RetryableEnrichmentError("model service transport failure") from exc
    except (
        httpx.HTTPError,
        BoundedHTTPRequestError,
        BoundedHTTPResponseInvalid,
        BoundedHTTPResponseTooLarge,
        EnrichmentValidationError,
        KeyError,
        TypeError,
    ):
        return None


def _find_related(
    conn, case_id: str, tags_json: str, title: str, limit: int = 3
) -> list[str]:
    from app.retrieval.fts_retriever import _escape_fts
    try:
        tags = json.loads(tags_json)
    except Exception:
        tags = []
    query_text = " ".join(tags) + " " + title
    fts_query = _escape_fts(query_text)
    if not fts_query:
        return []
    rows = conn.execute(
        """SELECT c.id FROM cases_fts
           JOIN cases c ON c.id = cases_fts.id
           WHERE cases_fts MATCH ? AND c.id != ? AND c.is_published=1
           ORDER BY (-cases_fts.rank) DESC
           LIMIT ?""",
        (fts_query, case_id, limit),
    ).fetchall()
    return [r["id"] for r in rows]


def enrich_all(
    ollama_url: str = DEFAULT_OLLAMA_URL,
    db_path: Path | None = None,
) -> None:
    ollama_url = normalize_ollama_base(ollama_url)
    # Fail once before opening or mutating the private database. Sink-local
    # checks remain in place immediately before each outbound request.
    require_private_model_recipient(ollama_url)
    conn = get_connection(path=db_path)
    _ensure_quarantine_schema(conn)
    conn.commit()
    rows = conn.execute(
        "SELECT id, title, problem, solution, version_notes, context_summary, "
        "tags, embedding FROM cases "
        "WHERE (context_summary = '' OR embedding IS NULL) "
        "AND is_published=1 ORDER BY id"
    ).fetchall()
    quarantined = {
        row["case_id"]: dict(row)
        for row in conn.execute(
            "SELECT case_id, source_fingerprint, failure_class, failure_stage, attempts "
            "FROM enrichment_quarantine"
        ).fetchall()
    }
    rows = [
        row
        for row in rows
        if (
            quarantined.get(row["id"]) is None
            or quarantined[row["id"]]["source_fingerprint"]
            != _source_fingerprint(
                dict(row),
                failure_stage=quarantined[row["id"]]["failure_stage"],
                ollama_url=ollama_url,
            )
            or (
                quarantined[row["id"]]["failure_class"] == "transient"
                and int(quarantined[row["id"]]["attempts"])
                < MAX_TRANSIENT_ENRICHMENT_ATTEMPTS
            )
        )
    ]
    total = len(rows)
    print(f"Кейсов для обогащения: {total}")

    for i, row in enumerate(rows):
        case = dict(row)
        metadata_fingerprint = _source_fingerprint(
            case, failure_stage="metadata", ollama_url=ollama_url
        )
        embedding_fingerprint = _source_fingerprint(
            case, failure_stage="embedding", ollama_url=ollama_url
        )
        print(f"  [{i+1}/{total}] {case['id']}")

        metadata_needed = not case["context_summary"]
        if metadata_needed:
            try:
                meta = _call_llm(case, ollama_url=ollama_url)
            except Exception as exc:
                if _is_retryable_failure(exc):
                    failure_class = _record_transient_failure(
                        conn,
                        case["id"],
                        metadata_fingerprint,
                        failure_stage="metadata",
                    )
                    conn.commit()
                    if failure_class == "transient":
                        print("    Временный сбой; повтор сохранён для следующего запуска")
                    else:
                        print("    Повторы исчерпаны; строка помещена в dead letter")
                else:
                    _quarantine(
                        conn,
                        case["id"],
                        metadata_fingerprint,
                        "llm_call_error",
                        failure_stage="metadata",
                    )
                    conn.commit()
                    print("    Ошибка вызова помещена в карантин")
                continue
            if meta is None:
                _quarantine(
                    conn,
                    case["id"],
                    metadata_fingerprint,
                    "invalid_model_output",
                    failure_stage="metadata",
                )
                conn.commit()
                print("    Некорректный ответ LLM помещён в карантин")
                continue

            try:
                context_summary = meta["context_summary"]
                tags = json.dumps(meta["tags"], ensure_ascii=False)
                affects_versions = json.dumps(
                    meta["affects_versions"], ensure_ascii=False
                )
                fixed_in_version = meta["fixed_in_version"]
                related = _find_related(conn, case["id"], tags, case["title"])
                conn.execute(
                    """UPDATE cases SET
                       context_summary = ?, tags = ?, affects_versions = ?,
                       fixed_in_version = ?, embedding = NULL
                       WHERE id = ?""",
                    (
                        context_summary,
                        tags,
                        affects_versions,
                        fixed_in_version,
                        case["id"],
                    ),
                )
                conn.execute(
                    "DELETE FROM case_similarities WHERE case_id=?", (case["id"],)
                )
                for rank, related_id in enumerate(related):
                    score = 1.0 - (rank * 0.1)
                    conn.execute(
                        "INSERT INTO case_similarities "
                        "(case_id, related_id, score) VALUES (?, ?, ?)",
                        (case["id"], related_id, score),
                    )
                conn.execute(
                    "DELETE FROM enrichment_quarantine WHERE case_id=?",
                    (case["id"],),
                )
                conn.commit()
                case["context_summary"] = context_summary
                case["tags"] = tags
                case["embedding"] = None
                print("    Метаданные и похожие кейсы сохранены")
            except Exception as exc:
                conn.rollback()
                if _is_retryable_failure(exc):
                    failure_class = _record_transient_failure(
                        conn,
                        case["id"],
                        metadata_fingerprint,
                        failure_stage="metadata",
                    )
                    message = (
                        "Временный сбой строки; повтор сохранён для следующего запуска"
                        if failure_class == "transient"
                        else "Повторы строки исчерпаны; строка помещена в dead letter"
                    )
                else:
                    _quarantine(
                        conn,
                        case["id"],
                        metadata_fingerprint,
                        "row_processing_error",
                        failure_stage="metadata",
                    )
                    message = "Ошибка строки помещена в карантин"
                conn.commit()
                print(f"    {message}")
                continue

        if case["embedding"] is None:
            try:
                embedding = _call_embedding(
                    f"{case['title']} {case.get('problem') or ''}", ollama_url
                )
                conn.execute(
                    "UPDATE cases SET embedding=? WHERE id=?",
                    (embedding, case["id"]),
                )
                conn.execute(
                    "DELETE FROM enrichment_quarantine WHERE case_id=?",
                    (case["id"],),
                )
                conn.commit()
                print("    Эмбеддинг сохранён")
            except Exception as exc:
                conn.rollback()
                if _is_retryable_failure(exc):
                    failure_class = _record_transient_failure(
                        conn,
                        case["id"],
                        embedding_fingerprint,
                        failure_stage="embedding",
                    )
                    message = (
                        "Временный сбой эмбеддинга; повтор сохранён"
                        if failure_class == "transient"
                        else "Повторы эмбеддинга исчерпаны; строка в dead letter"
                    )
                else:
                    _quarantine(
                        conn,
                        case["id"],
                        embedding_fingerprint,
                        "embedding_processing_error",
                        failure_stage="embedding",
                    )
                    message = "Ошибка эмбеддинга помещена в карантин"
                conn.commit()
                print(f"    {message}")

    conn.close()
    print("Обогащение завершено.")


def _ollama_url_arg(value: str) -> str:
    """Normalize and validate an explicitly configured HTTP(S) model endpoint."""
    try:
        return normalize_ollama_base(value)
    except OllamaConfigurationError:
        raise argparse.ArgumentTypeError(
            "must be a valid bare HTTP(S) Ollama origin"
        ) from None


def _validate_prepared_db(db_path: Path) -> Path:
    """Fail before SQLite can create or mutate an unintended database file."""
    resolved = db_path.expanduser().resolve(strict=False)
    error = (
        "must point to an existing prepared private intake database "
        "(run tools/telegram_intake.py first)"
    )
    if not resolved.is_file():
        raise ValueError(error)
    connection = None
    try:
        connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
        required = {"cases", "cases_fts", "case_similarities"}
        present = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE name IN (?, ?, ?)",
                tuple(sorted(required)),
            ).fetchall()
        }
    except sqlite3.Error as exc:
        raise ValueError(error) from exc
    finally:
        if connection is not None:
            connection.close()
    if present != required:
        raise ValueError(error)
    return resolved


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_INTAKE_DB_PATH,
        help="Private intake SQLite DB (default: ROOT/intake_kb.db)",
    )
    parser.add_argument(
        "--ollama-url",
        type=_ollama_url_arg,
        default=DEFAULT_OLLAMA_URL,
        help="Trusted Ollama base URL (default: OLLAMA_URL or loopback)",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        ollama_url = _ollama_url_arg(args.ollama_url)
    except argparse.ArgumentTypeError as exc:
        parser.error(f"argument --ollama-url: {exc}")
    try:
        require_private_model_recipient(ollama_url)
    except PrivateModelRecipientError as exc:
        parser.error(str(exc))
    try:
        db_path = _validate_prepared_db(args.db)
    except ValueError as exc:
        parser.error(f"argument --db: {exc}")
    enrich_all(ollama_url=ollama_url, db_path=db_path)


if __name__ == "__main__":
    main()
