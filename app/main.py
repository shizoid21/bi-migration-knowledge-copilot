"""Local-first BI migration knowledge copilot (FastAPI).

The public build uses a synthetic SQLite knowledge base. Deterministic FTS5
answers work offline; Ollama generation and embeddings are optional. Ollama
uses a loopback endpoint by default, but operators may configure another
trusted endpoint with ``OLLAMA_URL``.
"""
from __future__ import annotations
import hmac
import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.schemas import (
    AnswerObject,
    AskRequest,
    CaseDetail,
    CaseListResponse,
    ErrorResponse,
    HealthResponse,
    KbMetaResponse,
    SearchRequest,
    SearchResponse,
)
from app.db import init_db, get_connection, DB_PATH
from app.retrieval.fts_retriever import FtsRetriever, RetrievalUnavailableError
from app.compose.answer_composer import AnswerComposer, NO_SOURCES_WARNING
from app.query_router import QueryRouter
from app.llm import ollama_client as oll
from app.public_contract import is_public_synthetic_record

LLM_SYSTEM = (
    "Ты — локальный помощник по миграции дашбордов QlikView → PIX BI. "
    "Отвечай СТРОГО на основе КОНТЕКСТА (кейсы локальной базы знаний). "
    "Сначала зафиксируй поведение исходного отчёта, затем опиши целевую реализацию, "
    "риски для модели данных и проверку результата — только если это подтверждено контекстом. "
    "НЕ выдумывай функции или настройки PIX, которых нет в контексте; "
    "если точного ответа нет — честно скажи; пиши по-русски, практично.\n\n"
    "ФОРМАТ ОТВЕТА (строго три раздела, без отступлений):\n"
    "## Ответ\n"
    "[пошаговое решение; ссылайся в скобках только на точные ID из КОНТЕКСТА]\n\n"
    "## Уверенность\n"
    "[likely / unverified] — [краткое обоснование одной строкой; используй "
    "переданный уровень доказательности без повышения]\n\n"
    "## Что проверить\n"
    "[чеклист 2-4 пункта через новую строку; если нечего — напиши «—»]"
)


def _broaden(
    question: str,
    hits: list,
    version: str | None = None,
    plan: dict | None = None,
) -> list:
    """Add candidates without dropping the routed subject or version policy."""
    if plan is not None and (
        plan.get("abstain")
        or plan.get("domain_anchored") is False
        or plan.get("subject_specific") is False
        or plan.get("vendor_documentation_requested")
    ):
        return list(hits)
    seen = {h.get("id") for h in hits}
    out = list(hits)
    plan = plan or {}
    terms = _re.findall(r"[А-Яа-яЁёA-Za-z]{5,}", question)[:8]
    for t in terms:
        for h in retriever.search(
            t,
            max_hits=4,
            prefer=plan.get("prefer"),
            boost_terms=plan.get("boost_terms"),
            version=version,
            min_query_matches=2 if version else 1,
        ):
            if h.get("id") not in seen:
                seen.add(h.get("id"))
                out.append(h)
        if len(out) >= 12:
            break
    return out[:12]


def _llm_context(hits, limit: int = 6) -> str:
    """Контекст для LLM: данные кейсов из SQLite."""
    conn = get_connection()
    blocks = []
    try:
        for h in hits[:limit]:
            cid = h.get("id", "")
            seg = (
                f"[{cid}] {h.get('title','')} "
                f"(conf={h.get('confidence')}, type={h.get('source_type')}, "
                f"category={h.get('source_category') or 'unspecified'})"
            )
            row = conn.execute(
                "SELECT problem, solution, example, qv_analog, version_notes, context_summary "
                "FROM cases WHERE id=? AND is_published=1",
                (cid,)
            ).fetchone()
            if row:
                for k, lbl in (
                    ("context_summary", "Контекст"),
                    ("problem", "Проблема"),
                    ("solution", "Решение"),
                    ("example", "Пример"),
                    ("qv_analog", "Аналог QV"),
                    ("version_notes", "Версии"),
                ):
                    v = (row[k] or "").strip()
                    if v and v != "—" and not v.startswith("— "):
                        seg += f"\n  {lbl}: {v[:800]}"
            blocks.append(seg)
    finally:
        conn.close()
    return "\n\n".join(blocks)

import json as _json
import re as _re

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"

# ---- инициализация DB при старте ----
init_db()
retriever = FtsRetriever()
composer = AnswerComposer({})
query_router = QueryRouter()


def _retrieve(question: str, plan: dict, *, max_hits: int = 8, version: str | None = None) -> list:
    """Use a real KB inventory for meta queries; otherwise run ranked retrieval."""
    if plan.get("intent") == "sources":
        return retriever.source_overview()
    if plan.get("abstain"):
        return []
    if plan.get("domain_anchored") is False:
        return []
    if (
        plan.get("vendor_documentation_requested")
        and plan.get("documentation_vendor") != "PIX BI"
    ):
        return []
    min_query_matches = 2 if version or plan.get("subject_specific") is False else 1
    hits = retriever.search(
        question,
        max_hits=max_hits,
        prefer=plan.get("prefer"),
        boost_terms=plan.get("boost_terms"),
        version=version,
        min_query_matches=min_query_matches,
        source_types=(
            ["pixbi_documentation"]
            if plan.get("vendor_documentation_requested")
            else None
        ),
    )
    return hits

app = FastAPI(
    title="BI Migration Knowledge Copilot",
    version="1.0.0-demo",
    # FastAPI's default Swagger UI loads executable assets from a CDN, which
    # conflicts with the local-only CSP. The machine-readable contract remains
    # available at /openapi.json without weakening the browser policy.
    docs_url=None,
    redoc_url=None,
)

_TRUE_VALUES = {"1", "true", "yes", "on"}
_PROTECTED_API_PREFIX = "/api/"
_PUBLIC_DB_ESCAPE_ENV = "KB_ALLOW_NON_SYNTHETIC"
_PRIVATE_DB_TOKEN_ENV = "KB_PRIVATE_ACCESS_TOKEN"
_PRIVATE_DB_TOKEN_HEADER = "X-KB-Private-Token"
_MIN_PRIVATE_TOKEN_LENGTH = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_MAX_REQUEST_BODY_BYTES = 16 * 1024
_MAX_REQUEST_BODY_MESSAGES = 1024
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'none'; object-src 'none'; "
        "frame-ancestors 'none'; form-action 'self'; script-src 'self'; "
        "style-src 'self'; img-src 'self' data:; font-src 'self'; "
        "connect-src 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def _with_security_headers(response):
    for name, value in _SECURITY_HEADERS.items():
        if name not in response.headers:
            response.headers[name] = value
    return response


class RawRequestBodyLimitMiddleware:
    """Reject oversized HTTP bodies before Starlette/FastAPI parses them."""

    def __init__(self, app, *, max_bytes: int, max_messages: int) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.max_messages = max_messages

    async def _reject(
        self,
        scope,
        receive,
        send,
        *,
        malformed: bool = False,
        detail: str | None = None,
    ) -> None:
        status_code = 400 if malformed else 413
        error = "invalid_content_length" if malformed else "request_body_too_large"
        if detail is None:
            detail = (
                "Content-Length must be one non-negative decimal value."
                if malformed
                else f"Request body exceeds the {self.max_bytes}-byte limit."
            )
        response = _with_security_headers(
            JSONResponse({"error": error, "detail": detail}, status_code=status_code)
        )
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        content_lengths = [
            value
            for name, value in scope.get("headers", ())
            if name.lower() == b"content-length"
        ]
        if len(content_lengths) > 1:
            await self._reject(scope, receive, send, malformed=True)
            return
        if content_lengths:
            raw_length = content_lengths[0]
            if not raw_length or not raw_length.isdigit():
                await self._reject(scope, receive, send, malformed=True)
                return
            normalized_length = raw_length.lstrip(b"0") or b"0"
            maximum_length = str(self.max_bytes).encode("ascii")
            if (
                len(normalized_length) > len(maximum_length)
                or (
                    len(normalized_length) == len(maximum_length)
                    and normalized_length > maximum_length
                )
            ):
                await self._reject(scope, receive, send)
                return

        total = 0
        message_count = 0
        limit_error_detail = None

        async def limited_receive():
            nonlocal total, message_count, limit_error_detail
            if limit_error_detail is not None:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                message_count += 1
                chunk_size = len(message.get("body", b""))
                if (
                    message_count > self.max_messages
                    or total + chunk_size > self.max_bytes
                ):
                    # Do not return the offending message: FastAPI/Starlette must
                    # never parse bytes beyond either transport safety bound.
                    limit_error_detail = (
                        f"Request body exceeds the {self.max_bytes}-byte limit."
                        if total + chunk_size > self.max_bytes
                        else (
                            "Request body exceeds the "
                            f"{self.max_messages}-message transport limit."
                        )
                    )
                    return {"type": "http.disconnect"}
                total += chunk_size
            return message

        response_started = False
        rejection_sent = False

        async def guarded_send(message):
            nonlocal response_started, rejection_sent
            if limit_error_detail is not None:
                if not rejection_sent and not response_started:
                    rejection_sent = True
                    await self._reject(
                        scope,
                        receive,
                        send,
                        detail=limit_error_detail,
                    )
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if limit_error_detail is None or response_started:
                raise
        if limit_error_detail is not None and not rejection_sent and not response_started:
            await self._reject(
                scope,
                receive,
                send,
                detail=limit_error_detail,
            )


@app.exception_handler(RetrievalUnavailableError)
async def retrieval_unavailable_handler(_request: Request, _exc: RetrievalUnavailableError):
    return JSONResponse(
        {
            "error": "retrieval_unavailable",
            "detail": (
                "The local knowledge index is unavailable or inconsistent. "
                "Rebuild demo_kb.db and retry."
            ),
        },
        status_code=503,
    )


def _parse_authority(value: str | None) -> tuple[str, int | None] | None:
    """Parse a literal HTTP authority without DNS resolution or aliases."""
    if not value or value != value.strip():
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(f"//{value}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    host = (parsed.hostname or "").lower()
    if not host or (port is not None and port == 0):
        return None
    return host, port


def _effective_port(scheme: str, port: int | None) -> int | None:
    if port is not None:
        return port
    return {"http": 80, "https": 443}.get(scheme.lower())


def _origin_matches_request(origin: str, host_header: str, scheme: str) -> bool:
    """Accept only an exact same-origin loopback browser caller."""
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    origin_scheme = parsed.scheme.lower()
    if (
        origin_scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    request_authority = _parse_authority(host_header)
    origin_authority = _parse_authority(parsed.netloc)
    if request_authority is None or origin_authority is None:
        return False
    request_host, request_port = request_authority
    origin_host, origin_port = origin_authority
    return (
        request_host in _LOOPBACK_HOSTS
        and origin_host == request_host
        and origin_scheme == scheme.lower()
        and _effective_port(origin_scheme, origin_port)
        == _effective_port(scheme, request_port)
    )


def _private_access_token_matches(supplied_token: str | None) -> bool:
    expected = os.environ.get(_PRIVATE_DB_TOKEN_ENV, "")
    if (
        len(expected) < _MIN_PRIVATE_TOKEN_LENGTH
        or not expected.isascii()
        or supplied_token is None
        or not supplied_token.isascii()
    ):
        return False
    return hmac.compare_digest(supplied_token, expected)


def _non_synthetic_records_allowed(request: Request) -> bool:
    """Authorize an explicitly enabled private API request, failing closed."""
    opted_in = os.environ.get(_PUBLIC_DB_ESCAPE_ENV, "").strip().lower() in _TRUE_VALUES
    client_host = (request.client.host if request.client else "").lower()
    host_headers = request.headers.getlist("host")
    origin_headers = request.headers.getlist("origin")
    token_headers = request.headers.getlist(_PRIVATE_DB_TOKEN_HEADER)
    if (
        not opted_in
        or client_host not in _LOOPBACK_HOSTS
        or len(host_headers) != 1
        or len(token_headers) != 1
    ):
        return False
    authority = _parse_authority(host_headers[0])
    if authority is None or authority[0] not in _LOOPBACK_HOSTS:
        return False
    if len(origin_headers) > 1:
        return False
    if origin_headers and not _origin_matches_request(
        origin_headers[0], host_headers[0], request.url.scheme
    ):
        return False
    return _private_access_token_matches(token_headers[0])


def _database_is_synthetic() -> bool:
    """Classify every stored row; malformed or missing markers fail closed."""
    try:
        conn = get_connection()
    except Exception:
        return False
    try:
        rows = conn.execute(
            "SELECT id, source_type, source_category, source_url, ref, "
            "confidence, extra FROM cases"
        ).fetchall()
    except Exception:
        return False
    finally:
        conn.close()

    for row in rows:
        if not is_public_synthetic_record(row):
            return False
    return True


def _needs_public_database_guard(path: str) -> bool:
    return path.startswith(_PROTECTED_API_PREFIX) and path != "/api/health"


@app.middleware("http")
async def enforce_public_boundary_and_headers(request: Request, call_next):
    """Fail closed on non-demo records and add browser security headers."""
    if (
        _needs_public_database_guard(request.url.path)
        and not _non_synthetic_records_allowed(request)
        and not _database_is_synthetic()
    ):
        response = JSONResponse(
            {
                "error": "non_synthetic_database",
                "detail": (
                    "Non-synthetic knowledge records are blocked. Private inspection "
                    "requires explicit local authorization."
                ),
            },
            status_code=503,
        )
    else:
        response = await call_next(request)

    return _with_security_headers(response)


app.add_middleware(
    RawRequestBodyLimitMiddleware,
    max_bytes=_MAX_REQUEST_BODY_BYTES,
    max_messages=_MAX_REQUEST_BODY_MESSAGES,
)


def _deterministic_fallback(base: dict, warning: str | None = None) -> dict:
    """Return one stable fallback contract for JSON and SSE callers."""
    fallback = dict(base)
    fallback["mode"] = "deterministic_fallback"
    fallback.pop("llm_model", None)
    warnings = list(fallback.get("warnings") or [])
    if warning and warning not in warnings:
        warnings.append(warning)
    fallback["warnings"] = warnings
    return fallback


def _validated_answer(payload: dict) -> dict:
    """Enforce the advertised response contract on every JSON/SSE answer path."""
    return AnswerObject.model_validate(payload).model_dump(exclude_none=True)


_GENERATED_HEADINGS = ("## Ответ", "## Уверенность", "## Что проверить")
_BRACKETED_SOURCE_ID = _re.compile(
    r"[\[(]([A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+)[\])]"
)


def _generated_answer_error(
    text: str,
    visible_sources: list[dict],
    expected_confidence: str,
) -> str | None:
    """Reject ungrounded or malformed optional LLM output.

    The deterministic answer remains the safety net.  Generation is accepted
    only when it follows the public three-section contract and cites at least
    one retrieved record by its exact ID.  Any bracketed ID-like citation that
    was not retrieved fails closed instead of being displayed as evidence.
    """
    candidate = (text or "").strip()
    if not candidate:
        return "LLM не вернула текст"

    headings = [
        line.strip()
        for line in candidate.splitlines()
        if line.strip().startswith("## ")
    ]
    if headings != list(_GENERATED_HEADINGS):
        return "ответ LLM нарушил обязательную структуру из трёх разделов"

    sections = _re.split(
        r"(?m)^## (?:Ответ|Уверенность|Что проверить)\s*$",
        candidate,
    )
    if len(sections) != 4 or sections[0].strip() or any(
        not section.strip() for section in sections[1:]
    ):
        return "в ответе LLM есть пустой или лишний раздел"

    confidence_value = sections[2].strip().split(maxsplit=1)[0].casefold()
    if confidence_value != expected_confidence.casefold():
        return "ответ LLM противоречит уровню доказательности источников"

    allowed_ids = {
        str(source.get("id") or "").strip()
        for source in visible_sources
        if str(source.get("id") or "").strip()
    }
    cited_ids = set(_BRACKETED_SOURCE_ID.findall(candidate))
    unknown_ids = cited_ids - allowed_ids
    if unknown_ids:
        return "ответ LLM ссылается на источник, которого не было в retrieval"
    if not cited_ids:
        return "ответ LLM не содержит ссылки на извлечённый источник"
    return None


def _invalid_generation_warning(reason: str) -> str:
    return (
        f"{reason}. Показан детерминированный ответ из локальной базы знаний."
    )


def _generated_confidence(base: dict) -> str:
    """Optional prose generation never raises the evidence level."""
    confidence = base.get("confidence", "unverified")
    return "likely" if confidence in {"confirmed", "documentation", "internal_rule"} else confidence


def _generation_sources(base: dict) -> list[dict]:
    """Only evidence-bearing answer sources may ground generated prose."""
    return [
        source
        for source in (base.get("sources") or [])
        if source.get("relation", "supporting") in {"primary", "supporting"}
    ]


def _ollama_unavailable_warning(status: dict) -> str | None:
    if not status.get("reachable"):
        return (
            f"LLM (Ollama) недоступна по {status.get('url')}. Запусти `ollama serve` "
            f"и модель `{status.get('model')}`. Показан детерминированный ответ."
        )
    if not status.get("model_available"):
        return (
            f"Модель `{status.get('model')}` не найдена в Ollama. Установи её командой "
            "`ollama pull <model>` или выбери доступную модель. Показан детерминированный ответ."
        )
    return None


def _model_recipient_warning() -> str | None:
    """Fail closed before even probing a recipient for an outbound text call."""
    try:
        oll.require_private_model_recipient()
    except oll.PrivateModelRecipientError:
        return (
            "Передача текста модели заблокирована политикой получателя. "
            "Используй HTTPS с проверкой сертификата либо явно подтверди plaintext "
            "loopback на изолированном хосте через "
            "`KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL=1`. "
            "Показан детерминированный ответ."
        )
    return None


def _successful_stream_meta(base: dict, status: dict) -> dict:
    """Structured fields available before the first generated token."""
    generated_confidence = _generated_confidence(base)
    return {
        "sources": base.get("sources", []),
        "confidence": generated_confidence,
        "confidence_marker": {"likely": "🔶", "unverified": "❌"}.get(
            generated_confidence, base.get("confidence_marker", "❌")
        ),
        "version_notes": base.get("version_notes", []),
        "risks": base.get("risks", []),
        "clarify": base.get("clarify", []),
        "qa_checklist": base.get("qa_checklist", []),
        "used_user_context": False,
        "intent": base.get("intent"),
        "retrieval_rationale": base.get("retrieval_rationale", ""),
        "mode": "llm",
        "llm_model": status.get("model", ""),
        "warnings": [
            warning
            for warning in (base.get("warnings") or [])
            if warning != NO_SOURCES_WARNING
        ],
    }


@app.get("/api/health", response_model=HealthResponse)
def health():
    return {"status": "ok", "service": "bi-migration-knowledge-copilot", "mode": "local-demo"}


@app.get("/api/kb/meta", response_model=KbMetaResponse)
def kb_meta():
    conn = get_connection()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1"
        ).fetchone()[0]
        confirmed = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1 AND confidence='confirmed'"
        ).fetchone()[0]
        likely = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1 AND confidence='likely'"
        ).fetchone()[0]
        unverified = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1 AND confidence='unverified'"
        ).fetchone()[0]
        documentation = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1 AND confidence='documentation'"
        ).fetchone()[0]
        source_counts = {
            row["source_type"]: row["n"]
            for row in conn.execute(
                "SELECT source_type, COUNT(*) AS n FROM cases "
                "WHERE is_published=1 GROUP BY source_type"
            ).fetchall()
        }
        embedding_count = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1 AND embedding IS NOT NULL"
        ).fetchone()[0]
        synthetic_count = conn.execute(
            "SELECT COUNT(*) FROM cases "
            "WHERE is_published=1 AND source_category='synthetic_demo'"
        ).fetchone()[0]
    finally:
        conn.close()
    meta = {
        "kb_ready": total > 0,
        "public_kb": {
            "total_cases": total,
            "records_count": total,
            "cases_count": source_counts.get("community_case", 0) + source_counts.get("synthetic_case", 0),
            "recipes_count": source_counts.get("community_recipe", 0) + source_counts.get("synthetic_recipe", 0),
            "confidence": {
                "confirmed": confirmed,
                "likely": likely,
                "unverified": unverified,
                "documentation": documentation,
            },
        },
        "pixbi_docs": {
            "available": source_counts.get("pixbi_documentation", 0) > 0,
            "files_count": source_counts.get("pixbi_documentation", 0),
        },
        "project_guidance": {
            "available": source_counts.get("project_guidance", 0) > 0,
            "records_count": source_counts.get("project_guidance", 0),
        },
        "skills": {"available": False, "skills_count": 0},
        "llm": oll.ping(timeout=2),
        "synthetic_demo": total > 0 and synthetic_count == total,
        "runtime_dependencies": {
            "telegram_mcp": False,
            "private_context_required": False,
            "llm": "optional_ollama_loopback_default",
            "embeddings": {"available": embedding_count > 0, "records": embedding_count},
        },
    }
    if total == 0:
        meta["warnings"] = ["KB пуста. Запусти: python tools/build_sample_db.py"]
    return meta


@app.get("/api/kb/cases", response_model=CaseListResponse)
def kb_cases(limit: int = 1000, offset: int = 0):
    limit = max(1, min(limit, 1000))
    offset = max(0, min(offset, 100_000))
    conn = get_connection()
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE is_published=1"
        ).fetchone()[0]
        rows = conn.execute(
            """SELECT id, title, confidence, source_type, source_category,
                      tags, example, ref
               FROM cases WHERE is_published=1 ORDER BY id LIMIT ? OFFSET ?""",
            (limit, offset),
        ).fetchall()
        rows = list(rows)
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            tags = _json.loads(row["tags"] or "[]")
        except Exception:
            tags = []
        out.append({
            "id": row["id"],
            "title": row["title"],
            "confidence": row["confidence"],
            "source_type": row["source_type"],
            "classification": "demo",
            "topic": ", ".join(tags) if isinstance(tags, list) else "",
            "origin": row["source_category"],
            "has_code": bool((row["example"] or "").strip()),
            "legal_review": False,
        })
    return {"total": total, "returned": len(out), "offset": offset, "cases": out}


@app.get(
    "/api/kb/case/{case_id}",
    response_model=CaseDetail,
    responses={404: {"model": ErrorResponse, "description": "Case not found"}},
)
def kb_case(case_id: str):
    conn = get_connection()
    try:
        row = conn.execute(
            """SELECT id, title, problem, solution, example, qv_analog,
                      version_notes, confidence, source_type, source_category,
                      ref, extra, context_summary, tags, affects_versions,
                      fixed_in_version
               FROM cases WHERE id=? AND is_published=1""",
            (case_id,),
        ).fetchone()
        d = dict(row) if row else None
    finally:
        conn.close()
    if not d:
        return JSONResponse({"error": "not_found", "id": case_id}, status_code=404)
    try:
        d["extra"] = _json.loads(d.get("extra") or "{}")
    except Exception:
        d["extra"] = {}
    try:
        tags = _json.loads(d.get("tags") or "[]")
    except Exception:
        tags = []
    d["tags"] = tags
    try:
        affects_versions = _json.loads(d.get("affects_versions") or "[]")
        if not isinstance(affects_versions, list) or not all(
            isinstance(value, str) for value in affects_versions
        ):
            affects_versions = []
    except Exception:
        affects_versions = []
    d["affects_versions"] = affects_versions
    d["topic"] = ", ".join(tags) if isinstance(tags, list) else ""
    d["origin"] = d.get("source_category", "")
    d["has_code"] = bool((d.get("example") or "").strip())
    d["legal_review"] = False
    return d


@app.post("/api/search", response_model=SearchResponse)
def search(req: SearchRequest):
    plan = query_router.route(req.question)
    hits = _retrieve(req.question, plan, max_hits=req.max_hits)
    out = [{
        "id": h["id"], "title": h["title"], "confidence": h["confidence"],
        "score": h["score"], "match_reason": h["match_reason"],
        "source_type": h["source_type"], "source_category": h.get("source_category"),
        "ref": h["ref"], "context_summary": h.get("context_summary", ""),
        "related": h.get("related", []),
    } for h in hits]
    return {"query": req.question, "hits": out}


@app.post("/api/ask", response_model=AnswerObject)
def ask(req: AskRequest):
    plan = query_router.route(req.question)
    hits = _retrieve(req.question, plan, max_hits=8, version=req.version)
    ans = composer.compose(req.question, hits, plan=plan)
    ans["mode"] = "deterministic"
    return _validated_answer(ans)


@app.post("/api/ask_llm", response_model=AnswerObject)
def ask_llm(req: AskRequest):
    """RAG-ответ через настроенную Ollama (loopback по умолчанию).

    Вопрос и извлечённый контекст передаются endpoint из ``OLLAMA_URL``.
    Если Ollama недоступна — graceful fallback на детерминированный ответ."""
    plan = query_router.route(req.question)
    hits = _retrieve(req.question, plan, max_hits=8, version=req.version)
    if plan.get("intent") != "sources" and len(hits) < 4:
        hits = _broaden(req.question, hits, version=req.version, plan=plan)
    base = composer.compose(req.question, hits, plan=plan)   # источники + version/risks/qa берём отсюда

    if plan.get("intent") == "sources":
        base["mode"] = "deterministic"
        return _validated_answer(base)

    # Без retrieval evidence генерация была бы негрунтованной. Не вызываем даже
    # health-check Ollama: возвращаем тот же детерминированный контракт, что и
    # streaming endpoint.
    if not hits:
        return _validated_answer(_deterministic_fallback(base, NO_SOURCES_WARNING))

    recipient_warning = _model_recipient_warning()
    if recipient_warning:
        return _validated_answer(_deterministic_fallback(base, recipient_warning))

    status = oll.ping()
    unavailable_warning = _ollama_unavailable_warning(status)
    if unavailable_warning:
        return _validated_answer(_deterministic_fallback(base, unavailable_warning))

    messages = [
        {"role": "system", "content": LLM_SYSTEM},
        {"role": "user", "content":
            f"ВОПРОС: {req.question}\n\nКОНТЕКСТ (кейсы базы знаний):\n"
            f"{_llm_context(_generation_sources(base))}\n\n"
            f"УРОВЕНЬ ДОКАЗАТЕЛЬНОСТИ: {_generated_confidence(base)}\n\n"
            "Ответь строго по формату из system prompt (## Ответ / ## Уверенность / ## Что проверить): "
            "по шагам, со ссылками на id кейсов. Если контекста не хватает — честно скажи и перечисли, что уточнить."},
    ]
    try:
        raw = oll.chat(messages, timeout=180, think=req.deep)
        text = oll.strip_think(raw)
    except Exception as e:
        warning = (
            f"Ошибка обращения к LLM ({oll.safe_exception_class(e)}). "
            "Показан детерминированный ответ."
        )
        return _validated_answer(_deterministic_fallback(base, warning))

    generation_error = _generated_answer_error(
        text,
        _generation_sources(base),
        _generated_confidence(base),
    )
    if generation_error:
        return _validated_answer(_deterministic_fallback(
            base,
            _invalid_generation_warning(generation_error),
        ))

    base["answer"] = text
    base["mode"] = "llm"
    base["llm_model"] = status.get("model")
    # Optional generation can rephrase retrieved evidence, never strengthen it.
    base["confidence"] = _generated_confidence(base)
    if base["confidence"] == "likely":
        base["confidence_marker"] = "🔶"
    # убираем предупреждение «нет источников» детерминированного пути — LLM сформировал ответ
    base["warnings"] = [w for w in (base.get("warnings") or []) if w != NO_SOURCES_WARNING]
    base["used_user_context"] = False
    return _validated_answer(base)


@app.post(
    "/api/ask_llm_stream",
    responses={
        200: {
            "description": (
                "Validated server-sent events when Ollama is available, or an "
                "AnswerObject JSON deterministic fallback before streaming starts."
            ),
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": (
                        "event: meta\ndata: {\"mode\":\"llm\"}\n\n"
                        "event: token\ndata: {\"text\":\"## Ответ...\"}\n\n"
                        "event: done\ndata: {}\n\n"
                    ),
                },
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/AnswerObject"}
                },
            },
        }
    },
)
def ask_llm_stream(req: AskRequest):
    """SSE-стриминг: meta-событие (источники) → token-события (чанки LLM) → done.
    До начала SSE fallback возвращается как JSON. После начала SSE событие
    ``fallback`` несёт полный детерминированный контракт. LLM-текст
    буферизуется и проверяется до первого ``token``, поэтому fallback не
    заменяет уже опубликованный частичный ответ."""
    plan = query_router.route(req.question)
    hits = _retrieve(req.question, plan, max_hits=8, version=req.version)
    if plan.get("intent") != "sources" and len(hits) < 4:
        hits = _broaden(req.question, hits, version=req.version, plan=plan)
    base = composer.compose(req.question, hits, plan=plan)

    if plan.get("intent") == "sources":
        base["mode"] = "deterministic"
        return JSONResponse(_validated_answer(base))

    if not hits:
        return JSONResponse(_validated_answer(_deterministic_fallback(base, NO_SOURCES_WARNING)))

    recipient_warning = _model_recipient_warning()
    if recipient_warning:
        return JSONResponse(
            _validated_answer(_deterministic_fallback(base, recipient_warning))
        )

    status = oll.ping()
    unavailable_warning = _ollama_unavailable_warning(status)
    if unavailable_warning:
        return JSONResponse(_validated_answer(_deterministic_fallback(base, unavailable_warning)))

    messages = [
        {"role": "system", "content": LLM_SYSTEM},
        {"role": "user", "content":
            f"ВОПРОС: {req.question}\n\nКОНТЕКСТ (кейсы базы знаний):\n"
            f"{_llm_context(_generation_sources(base))}\n\n"
            f"УРОВЕНЬ ДОКАЗАТЕЛЬНОСТИ: {_generated_confidence(base)}\n\n"
            "Ответь строго по формату из system prompt (## Ответ / ## Уверенность / ## Что проверить)."},
    ]

    def _generate():
        meta = _successful_stream_meta(_validated_answer({**base, "mode": "deterministic"}), status)
        yield f"event: meta\ndata: {_json.dumps(meta, ensure_ascii=False)}\n\n"

        stripper = oll.ThinkStripper()
        generated_parts: list[str] = []
        try:
            for chunk in oll.chat_stream(messages, timeout=180, think=req.deep):
                text = stripper.feed(chunk)
                if text:
                    generated_parts.append(text)
        except Exception as e:
            warning = (
                f"Ошибка обращения к LLM ({oll.safe_exception_class(e)}). "
                "Показан детерминированный ответ."
            )
            fallback = _validated_answer(_deterministic_fallback(base, warning))
            # Generated text is buffered and validated before release, so an
            # interrupted or ungrounded response is never shown even briefly.
            fallback["replace_partial"] = False
            yield f"event: fallback\ndata: {_json.dumps(fallback, ensure_ascii=False)}\n\n"
            yield "event: done\ndata: {}\n\n"
            return

        generated_text = "".join(generated_parts).strip()
        generation_error = _generated_answer_error(
            generated_text,
            _generation_sources(base),
            _generated_confidence(base),
        )
        if generation_error:
            fallback = _validated_answer(_deterministic_fallback(
                base,
                _invalid_generation_warning(generation_error),
            ))
            fallback["replace_partial"] = False
            yield f"event: fallback\ndata: {_json.dumps(fallback, ensure_ascii=False)}\n\n"
        else:
            yield f"event: token\ndata: {_json.dumps({'text': generated_text}, ensure_ascii=False)}\n\n"

        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---- статика фронтенда (после API-роутов) ----
@app.get("/")
def root_index():
    return FileResponse(str(WEB / "index.html"))


if WEB.exists():
    app.mount("/", StaticFiles(directory=str(WEB), html=True), name="web")
