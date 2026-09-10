from __future__ import annotations
import os
import unicodedata
from collections.abc import Mapping
from typing import List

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

KEYWORDS: List[str] = [
    "AGGR", "Set Analysis", "PIX", "QlikView", "ClickHouse",
    "мера", "атрибут", "формула", "выражение", "фильтр",
    "TOTAL", "витрина", "дашборд", "сводная", "SQL",
    "PIX Meta", "модель данных", "миграция", "IF(", "AGGR(",
]

DRAFT_FIELDS = (
    "title",
    "problem",
    "solution",
    "example",
    "qv_analog",
    "version_notes",
    "confidence",
    "risks",
)
_REQUIRED_NONEMPTY_FIELDS = ("title", "problem", "solution")
_CONFIDENCE_VALUES = frozenset({"confirmed", "likely", "unverified"})
_FIELD_LIMITS = {
    "title": 80,
    "problem": 4_000,
    "solution": 4_000,
    "example": 8_000,
    "qv_analog": 4_000,
    "version_notes": 2_000,
    "confidence": 10,
    "risks": 4_000,
}
MAX_DRAFT_CHARS = 24_000
MAX_MODEL_INPUT_CHARS = 32_000
MAX_MODEL_RESPONSE_CHARS = 32_000
MAX_MODEL_TOKENS = 2_048
MAX_MODEL_ENVELOPE_BYTES = 256 * 1024
DEFAULT_EXTRACTOR_OLLAMA_URL = os.environ.get(
    "OLLAMA_URL",
    "http://127.0.0.1:11434",
)


class DraftValidationError(ValueError):
    """The extractor returned data that cannot safely enter the knowledge base."""


class ExtractionError(RuntimeError):
    """The local model response could not be interpreted as an extractor result."""


def _normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    value = value.strip()
    for character in value:
        category = unicodedata.category(character)
        if character != "\n" and category in {"Cc", "Cf", "Cs"}:
            raise DraftValidationError("draft contains an unsafe control character")
    return value


def normalize_draft(value: Mapping[str, object]) -> dict[str, str]:
    """Validate and normalize the closed extractor schema.

    The returned plain dict is the sole representation shown to a reviewer and
    later persisted.  Nothing is silently coerced or truncated.
    """
    if not isinstance(value, Mapping):
        raise DraftValidationError("draft must be a mapping")
    actual_keys = set(value.keys())
    expected_keys = set(DRAFT_FIELDS)
    if actual_keys != expected_keys:
        raise DraftValidationError("draft keys do not match the closed schema")

    normalized: dict[str, str] = {}
    for field in DRAFT_FIELDS:
        raw = value[field]
        if not isinstance(raw, str):
            raise DraftValidationError(f"draft field {field!r} must be a string")
        text = _normalize_text(raw)
        if len(text) > _FIELD_LIMITS[field]:
            raise DraftValidationError(f"draft field {field!r} exceeds its length limit")
        normalized[field] = text

    if any(not normalized[field] for field in _REQUIRED_NONEMPTY_FIELDS):
        raise DraftValidationError("title, problem, and solution must be non-empty")
    if normalized["confidence"] not in _CONFIDENCE_VALUES:
        raise DraftValidationError("confidence is outside the allowed enum")
    if sum(len(normalized[field]) for field in DRAFT_FIELDS) > MAX_DRAFT_CHARS:
        raise DraftValidationError("draft exceeds the total size limit")
    return normalized

_SYSTEM = """\
Ты извлекаешь KB-кейс из сообщения Telegram-сообщества PIX BI.
Верни JSON строго следующей структуры (без лишних ключей):
{
  "title": "Краткое название кейса (до 80 символов)",
  "problem": "Описание проблемы или вопроса",
  "solution": "Решение или ответ",
  "example": "Пример кода/формулы если есть, иначе пустая строка",
  "qv_analog": "Аналог в QlikView если упоминается, иначе пустая строка",
  "version_notes": "Заметки о версиях PIX BI если есть, иначе пустая строка",
  "confidence": "confirmed|likely|unverified",
  "risks": "Риски или ограничения если упоминаются, иначе пустая строка"
}
Правила:
- Если сообщение не содержит техническую проблему + решение по PIX BI — верни null
- confidence=confirmed только при явном подтверждении что решение работает
- confidence=unverified если решение теоретическое без проверки
- confidence=likely для большинства практических советов от участников
- Не выдумывай детали которых нет в тексте
- Пиши по-русски
"""


def is_candidate(text: str) -> bool:
    """Быстрый фильтр: достаточно длинное и содержит хотя бы одно BI-ключевое слово."""
    if len(text) < 60:
        return False
    text_up = text.upper()
    return any(kw.upper() in text_up for kw in KEYWORDS)


def extract_draft(
    msg: dict,
    ollama_url: str = DEFAULT_EXTRACTOR_OLLAMA_URL,
) -> dict | None:
    """Вызвать Ollama JSON-mode для извлечения KB-кейса из текста сообщения.

    Возвращает dict с полями кейса или None если LLM решил что это не кейс.
    """
    text = msg.get("text")
    if not isinstance(text, str):
        raise ExtractionError("extractor input must be text")
    if len(text) > MAX_MODEL_INPUT_CHARS:
        raise ExtractionError("extractor input exceeds the model input limit")

    try:
        base_url = normalize_ollama_base(ollama_url)
    except OllamaConfigurationError:
        raise ExtractionError("invalid Ollama endpoint configuration") from None

    payload = {
        "model": "qwen3:14b",
        "prompt": text,
        "system": _SYSTEM,
        "format": "json",
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": MAX_MODEL_TOKENS},
    }
    try:
        require_private_model_recipient(base_url)
    except PrivateModelRecipientError:
        raise ExtractionError("private model recipient is not approved") from None
    try:
        envelope = post_json_bounded(
            base_url + "/api/generate",
            json_payload=payload,
            timeout=90.0,
            max_response_bytes=MAX_MODEL_ENVELOPE_BYTES,
        )
    except (BoundedHTTPResponseInvalid, BoundedHTTPResponseTooLarge):
        raise ExtractionError("model response envelope is invalid") from None
    except BoundedHTTPRequestError:
        raise ExtractionError("model request configuration is invalid") from None
    if not isinstance(envelope, Mapping):
        raise ExtractionError("model response envelope must be a mapping")
    if envelope.get("done") is not True:
        raise ExtractionError("model response envelope is incomplete")
    raw = envelope.get("response")
    if not isinstance(raw, str):
        raise ExtractionError("model response must contain a text response")
    if len(raw) > MAX_MODEL_RESPONSE_CHARS:
        raise ExtractionError("model response exceeds the size limit")
    try:
        data = loads_strict_json(raw)
    except BoundedHTTPResponseInvalid:
        raise ExtractionError("model response is not valid JSON") from None
    if data is None:
        return None
    return normalize_draft(data)


def next_case_id(conn) -> str:
    """Сгенерировать следующий свободный PIX-TG-NNNN ID на основе максимального в DB."""
    row = conn.execute(
        "SELECT MAX(CAST(SUBSTR(id, 8) AS INTEGER)) FROM cases WHERE id LIKE 'PIX-TG-%'"
    ).fetchone()
    n = (row[0] or 0) + 1
    return f"PIX-TG-{n:04d}"
