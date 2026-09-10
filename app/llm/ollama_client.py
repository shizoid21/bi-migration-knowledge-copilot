"""Минимальный клиент Ollama (stdlib, без внешних зависимостей).

Endpoint по умолчанию — loopback ``127.0.0.1:11434``. Если ``OLLAMA_URL``
переопределён, переданные сообщения (включая вопрос и retrieved context у
runtime-вызывающего кода) отправляются на этот настроенный доверенный endpoint.
"""
from __future__ import annotations
import ipaddress
import json
import os
import re
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import urlsplit

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:14b")
_SAFE_ENDPOINT_FALLBACK = "configured Ollama endpoint"
_SAFE_LOOPBACK_ENDPOINT = "loopback Ollama endpoint"
_PRIVATE_MODEL_ACK_ENV = "KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL"
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_SAFE_HOST_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$", re.I)
_SAFE_EXCEPTION_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

# Response limits are deliberately generous for a 2,048-token answer while
# still placing a hard ceiling on every model-controlled allocation.  Keep
# these limits independent: Content-Length is only an early rejection signal,
# because a peer can omit or lie about it.
_MAX_JSON_RESPONSE_BYTES = 1 * 1024 * 1024
_MAX_STREAM_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_STREAM_LINE_BYTES = 256 * 1024
_MAX_STREAM_TEXT_BYTES = 1 * 1024 * 1024
_MAX_STREAM_READS = 256
_MAX_STREAM_RECORDS = 8192
_MAX_STREAM_CHUNKS = 4096
_STREAM_READ_CHUNK_BYTES = 16 * 1024
_MAX_THINK_BUFFER_CHARS = 256 * 1024
_MAX_PREDICT_TOKENS = 2048
_JSON_RECORD_WHITESPACE = b" \t\r"


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so prompts never move to an undeclared recipient."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Ollama redirect rejected",
            headers,
            fp,
        )


def _build_direct_http_opener() -> urllib.request.OpenerDirector:
    """Build an HTTP(S)-only opener with no ambient proxy discovery."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _RejectRedirects(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_DIRECT_OPENER = _build_direct_http_opener()


def _urlopen(target, timeout: int):
    """Open the configured model endpoint without ambient proxy discovery."""
    return _DIRECT_OPENER.open(target, timeout=timeout)


class OllamaConfigurationError(ValueError):
    """The configured Ollama recipient is not an allowed HTTP(S) origin."""

    def __init__(self):
        super().__init__("Invalid Ollama endpoint configuration")


class OllamaResponseTooLarge(RuntimeError):
    """The model endpoint exceeded a fixed local response boundary."""

    def __init__(self):
        # Never include peer-controlled headers, body fragments, or URLs.
        super().__init__("Ollama response exceeded a configured limit")


class OllamaProtocolError(RuntimeError):
    """The model endpoint returned an invalid bounded-response envelope."""

    def __init__(self):
        # Keep API diagnostics useful without reflecting untrusted bytes.
        super().__init__("Invalid Ollama response envelope")


class PrivateModelRecipientError(RuntimeError):
    """Private data may not be sent to an unapproved model recipient."""

    def __init__(self):
        super().__init__("Private model recipient is not approved")


def normalize_ollama_base(url: str | None = None) -> str:
    """Validate one Ollama origin and return canonical ``scheme://host[:port]``.

    A base path is deliberately unsupported: only an empty path or one trailing
    slash is accepted. API paths are appended by this module after validation.
    """
    configured_url = OLLAMA_URL if url is None else url
    if not isinstance(configured_url, str) or not configured_url:
        raise OllamaConfigurationError()
    if any(
        char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"}
        for char in configured_url
    ):
        raise OllamaConfigurationError()
    try:
        parsed = urlsplit(configured_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
        if (
            scheme not in {"http", "https"}
            or not parsed.netloc
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or "?" in configured_url
            or "#" in configured_url
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or parsed.netloc.endswith(":")
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise OllamaConfigurationError()
        host = host.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, OllamaConfigurationError):
            raise
        raise OllamaConfigurationError() from None

    if ":" in host:
        try:
            if "%" in host:
                raise ValueError
            ipaddress.IPv6Address(host)
        except ValueError:
            raise OllamaConfigurationError() from None
        host_label = f"[{host}]"
    elif (
        len(host) <= 253
        and all(
            _SAFE_HOST_LABEL_RE.fullmatch(label)
            for label in host.rstrip(".").split(".")
        )
    ):
        host_label = host
    else:
        raise OllamaConfigurationError()

    port_label = f":{port}" if port is not None else ""
    return f"{scheme}://{host_label}{port_label}"


def safe_endpoint_label(url: str | None = None) -> str:
    """Return only a generic scope label; never disclose a configured origin."""
    try:
        base_url = normalize_ollama_base(url)
    except OllamaConfigurationError:
        return _SAFE_ENDPOINT_FALLBACK
    host = (urlsplit(base_url).hostname or "").lower()
    if host in {"127.0.0.1", "::1", "localhost"}:
        return _SAFE_LOOPBACK_ENDPOINT
    return _SAFE_ENDPOINT_FALLBACK


def safe_exception_class(exc: BaseException) -> str:
    """Return a non-sensitive exception category suitable for API metadata."""
    name = type(exc).__name__
    return name if _SAFE_EXCEPTION_RE.fullmatch(name) else "OllamaError"


def endpoint_scope(url: str | None = None) -> str:
    """Describe whether the configured URL is plainly loopback."""
    try:
        base_url = normalize_ollama_base(url)
    except OllamaConfigurationError:
        return "configured"
    host = (urlsplit(base_url).hostname or "").lower()
    return "loopback" if host in {"127.0.0.1", "::1", "localhost"} else "configured"


def require_private_model_recipient(url: str | None = None) -> str:
    """Authorize a recipient before any private prompt or context is sent.

    Certificate-validated HTTPS is the safe default. Plain HTTP is accepted
    only for a literal loopback host and only after an explicit, call-time
    acknowledgement that loopback identifies a location, not a process.
    Remote plaintext HTTP is never accepted.
    """
    try:
        base_url = normalize_ollama_base(url)
    except OllamaConfigurationError:
        raise PrivateModelRecipientError() from None

    parsed = urlsplit(base_url)
    if parsed.scheme == "https":
        return base_url

    host = (parsed.hostname or "").lower()
    acknowledged = os.environ.get(_PRIVATE_MODEL_ACK_ENV, "").strip().lower()
    if host in {"127.0.0.1", "::1", "localhost"} and acknowledged in _TRUE_ENV_VALUES:
        return base_url
    raise PrivateModelRecipientError()


def _declared_content_length(response) -> int | None:
    """Return one strict Content-Length value without reflecting the header."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return None

    values = None
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all("Content-Length")
    if values is None:
        get = getattr(headers, "get", None)
        value = get("Content-Length") if callable(get) else None
        values = [] if value is None else [value]

    if not values:
        return None
    if len(values) != 1:
        raise OllamaProtocolError()
    value = str(values[0]).strip()
    if not value.isascii() or not value.isdecimal():
        raise OllamaProtocolError()
    if len(value) > 20:
        raise OllamaResponseTooLarge()
    return int(value)


def _check_content_length(response, limit: int) -> None:
    declared = _declared_content_length(response)
    if declared is not None and declared > limit:
        raise OllamaResponseTooLarge()


def _read_bounded(response, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes and reject a truncated response."""
    _check_content_length(response, limit)
    body = response.read(limit + 1)
    if not isinstance(body, bytes):
        raise OllamaProtocolError()
    if len(body) > limit:
        raise OllamaResponseTooLarge()
    return body


def _reject_json_constant(_value: str):
    """Reject non-standard JSON values such as NaN and Infinity."""
    raise OllamaProtocolError()


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    """Build a JSON object while rejecting ambiguous duplicate names."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise OllamaProtocolError()
        result[key] = value
    return result


def _load_json_mapping(text: str) -> dict:
    try:
        data = json.loads(
            text,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, RecursionError):
        raise OllamaProtocolError() from None
    if not isinstance(data, dict):
        raise OllamaProtocolError()
    return data


def _read_json_bounded(response, limit: int) -> dict:
    try:
        text = _read_bounded(response, limit).decode("utf-8")
    except UnicodeDecodeError:
        raise OllamaProtocolError() from None
    return _load_json_mapping(text)


def _validated_chat_record(
    data: dict,
    *,
    require_terminal: bool = False,
) -> tuple[str, bool]:
    """Validate one standard Ollama chat response record."""
    if not isinstance(data, dict):
        raise OllamaProtocolError()

    done = data.get("done")
    if type(done) is not bool or (require_terminal and done is not True):
        raise OllamaProtocolError()

    message = data.get("message")
    if not isinstance(message, dict):
        raise OllamaProtocolError()
    content = message.get("content")
    if not isinstance(content, str):
        raise OllamaProtocolError()
    return content, done


def _iter_bounded_ndjson(response):
    """Yield bounded NDJSON records using fixed-size reads, never line iteration."""
    _check_content_length(response, _MAX_STREAM_RESPONSE_BYTES)
    pending = bytearray()
    total_bytes = 0
    read_count = 0
    record_count = 0

    while True:
        remaining_probe = _MAX_STREAM_RESPONSE_BYTES - total_bytes + 1
        read_size = min(_STREAM_READ_CHUNK_BYTES, remaining_probe)
        raw = response.read(read_size)
        if not isinstance(raw, bytes):
            raise OllamaProtocolError()
        if not raw:
            break
        read_count += 1
        if read_count > _MAX_STREAM_READS:
            raise OllamaResponseTooLarge()
        if len(raw) > read_size:
            raise OllamaProtocolError()
        total_bytes += len(raw)
        if total_bytes > _MAX_STREAM_RESPONSE_BYTES:
            raise OllamaResponseTooLarge()
        pending.extend(raw)

        while True:
            newline = pending.find(b"\n")
            if newline < 0:
                break
            if newline > _MAX_STREAM_LINE_BYTES:
                raise OllamaResponseTooLarge()
            line = bytes(pending[:newline])
            del pending[:newline + 1]
            if not line.strip(_JSON_RECORD_WHITESPACE):
                continue
            record_count += 1
            if record_count > _MAX_STREAM_RECORDS:
                raise OllamaResponseTooLarge()
            yield line

        if len(pending) > _MAX_STREAM_LINE_BYTES:
            raise OllamaResponseTooLarge()

    if pending.strip(_JSON_RECORD_WHITESPACE):
        record_count += 1
        if record_count > _MAX_STREAM_RECORDS:
            raise OllamaResponseTooLarge()
        yield bytes(pending)


def _post(base_url: str, path: str, payload: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        base_url + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    require_private_model_recipient(base_url)
    with _urlopen(req, timeout=timeout) as r:
        return _read_json_bounded(r, _MAX_JSON_RESPONSE_BYTES)


def ping(timeout: int = 3) -> dict:
    """Доступна ли Ollama и есть ли нужная модель."""
    try:
        base_url = normalize_ollama_base()
        with _urlopen(base_url + "/api/tags", timeout=timeout) as r:
            data = _read_json_bounded(r, _MAX_JSON_RESPONSE_BYTES)
        models = [m.get("name", "") for m in data.get("models", [])]
        base = OLLAMA_MODEL.split(":")[0]
        requested_has_tag = ":" in OLLAMA_MODEL
        return {
            "reachable": True, "url": safe_endpoint_label(), "model": OLLAMA_MODEL,
            "endpoint_scope": endpoint_scope(),
            # точное совпадение имени модели; если тег не указан — совпадение по base-имени
            "model_available": any(
                (m or "") == OLLAMA_MODEL
                if requested_has_tag
                else (m or "").split(":")[0] == base
                for m in models
            ),
        }
    except Exception as e:
        return {
            "reachable": False,
            "url": safe_endpoint_label(),
            "model": OLLAMA_MODEL,
            "endpoint_scope": endpoint_scope(),
            "error": safe_exception_class(e),
        }


def chat(messages: list[dict], model: str | None = None, timeout: int = 180,
         temperature: float = 0.2, think: bool = False) -> str:
    # Every message is sent to OLLAMA_URL; callers must trust overrides.
    base_url = normalize_ollama_base()
    payload = {
        "model": model or OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "keep_alive": "30m",
        "think": think,  # False = без скрытого <think>-блока → быстрый ответ (qwen3)
        "options": {
            "temperature": temperature,
            "num_predict": _MAX_PREDICT_TOKENS,
        },
    }
    require_private_model_recipient(base_url)
    data = _post(base_url, "/api/chat", payload, timeout)
    content, _ = _validated_chat_record(data, require_terminal=True)
    return content.strip()


def strip_think(text: str) -> str:
    """Убрать <think>…</think> у reasoning-моделей (qwen3 и пр.)."""
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


class ThinkStripper:
    """Конечный автомат: отбрасывает <think>...</think> в стриминге, пропускает остальное."""

    def __init__(self):
        self._buf = ""
        self._state = "pre"  # "pre" | "think" | "done"

    def feed(self, chunk: str) -> str:
        """Принять чанк, вернуть текст для отправки клиенту (может быть '')."""
        if not isinstance(chunk, str):
            raise OllamaProtocolError()
        if self._state == "done":
            return chunk
        if len(chunk) > _MAX_THINK_BUFFER_CHARS:
            raise OllamaResponseTooLarge()
        self._buf += chunk
        if len(self._buf) > _MAX_THINK_BUFFER_CHARS:
            raise OllamaResponseTooLarge()
        if self._state == "pre":
            s = self._buf.lstrip()
            if not s:
                return ""
            if len(s) < 7 and s[0] == "<":
                return ""  # неполный тег — ждём ещё данных
            if s.startswith("<think>"):
                self._state = "think"
                self._buf = s[7:]
            else:
                self._state = "done"
                out = self._buf
                self._buf = ""
                return out
        if self._state == "think":
            end = self._buf.find("</think>")
            if end >= 0:
                self._state = "done"
                out = self._buf[end + 8:].lstrip("\n")
                self._buf = ""
                return out
            # Hidden reasoning is discarded as it arrives.  Retain only the
            # suffix that could be the start of a split closing tag.
            self._buf = self._buf[-(len("</think>") - 1):]
        return ""


def chat_stream(messages: list[dict], model: str | None = None,
                timeout: int = 180, temperature: float = 0.2, think: bool = False):
    """Генератор: стримит чанки ответа из Ollama /api/chat построчно (NDJSON).
    think=False (по умолчанию) отключает скрытый <think>-блок qwen3 → первый токен почти сразу."""
    base_url = normalize_ollama_base()
    payload = {
        "model": model or OLLAMA_MODEL,
        "messages": messages,
        "stream": True,
        "keep_alive": "30m",
        "think": think,
        "options": {
            "temperature": temperature,
            "num_predict": _MAX_PREDICT_TOKENS,
        },
    }

    def _generate():
        req = urllib.request.Request(
            base_url + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        require_private_model_recipient(base_url)
        with _urlopen(req, timeout=timeout) as r:
            yielded_chunks = 0
            yielded_text_bytes = 0
            terminal_seen = False
            for raw_line in _iter_bounded_ndjson(r):
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    raise OllamaProtocolError() from None
                data = _load_json_mapping(line)

                # A terminal event completes one response. Any later nonblank
                # event makes the envelope ambiguous and therefore invalid.
                if terminal_seen:
                    raise OllamaProtocolError()

                chunk, done = _validated_chat_record(data)
                if chunk:
                    yielded_chunks += 1
                    yielded_text_bytes += len(chunk.encode("utf-8"))
                    if (
                        yielded_chunks > _MAX_STREAM_CHUNKS
                        or yielded_text_bytes > _MAX_STREAM_TEXT_BYTES
                    ):
                        raise OllamaResponseTooLarge()
                    yield chunk
                if done is True:
                    terminal_seen = True

            if not terminal_seen:
                raise OllamaProtocolError()

    return _generate()
