"""HTTPX options for direct model-service calls.

HTTPX normally reads proxy and certificate settings together when ``trust_env``
is enabled.  Model traffic must not use ambient proxies, but deployments may
still need an explicitly configured private certificate authority.
"""
from __future__ import annotations

import json
import math
import os
import ssl

import httpx

_READ_CHUNK_BYTES = 16 * 1024
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_CHUNKS = 4096
_MAX_JSON_NESTING = 64
_SAFE_ERROR_URL = "https://model.invalid/"


class BoundedHTTPResponseTooLarge(RuntimeError):
    """A model response exceeded the caller-selected byte boundary."""

    def __init__(self):
        super().__init__("Model response exceeded a configured limit")


class BoundedHTTPResponseInvalid(RuntimeError):
    """A model response could not be safely decoded inside the boundary."""

    def __init__(self):
        super().__init__("Invalid model response envelope")


class BoundedHTTPRequestError(RuntimeError):
    """Local request or certificate configuration is invalid."""

    def __init__(self):
        super().__init__("Invalid model request configuration")


class _StrictJSONViolation(ValueError):
    """Internal marker whose message must never cross the model boundary."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJSONViolation()
        result[key] = value
    return result


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise _StrictJSONViolation()
    return number


def _reject_nonstandard_constant(_value: str) -> object:
    raise _StrictJSONViolation()


def _validate_json_tree(value: object) -> None:
    """Reject excessive nesting and strings that cannot round-trip as UTF-8."""
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        current, parent_depth = stack.pop()
        if isinstance(current, dict):
            depth = parent_depth + 1
            if depth > _MAX_JSON_NESTING:
                raise _StrictJSONViolation()
            for key, child in current.items():
                key.encode("utf-8", errors="strict")
                stack.append((child, depth))
        elif isinstance(current, list):
            depth = parent_depth + 1
            if depth > _MAX_JSON_NESTING:
                raise _StrictJSONViolation()
            stack.extend((child, depth) for child in current)
        elif isinstance(current, str):
            current.encode("utf-8", errors="strict")
        elif isinstance(current, float) and not math.isfinite(current):
            raise _StrictJSONViolation()


def loads_strict_json(document: str | bytes | bytearray) -> object:
    """Decode model-controlled JSON without ambiguous or non-finite values.

    The public error is intentionally generic: decoder diagnostics can contain
    fragments of a private response. Unknown fields and ordinary JSON scalar
    types are otherwise preserved for caller-specific schema validation.
    """
    try:
        if isinstance(document, str):
            document.encode("utf-8", errors="strict")
            text = document
        elif isinstance(document, (bytes, bytearray)):
            text = bytes(document).decode("utf-8", errors="strict")
        else:
            raise _StrictJSONViolation()

        value = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_nonstandard_constant,
            parse_float=_finite_float,
        )
        _validate_json_tree(value)
        return value
    except (
        UnicodeDecodeError,
        UnicodeEncodeError,
        json.JSONDecodeError,
        _StrictJSONViolation,
        OverflowError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        raise BoundedHTTPResponseInvalid() from None


def direct_httpx_options() -> dict[str, object]:
    """Return proxy-independent HTTPX options with environment CA support.

    The certificate-file-before-directory precedence intentionally matches
    HTTPX 0.28.1's ``create_ssl_context`` behavior.
    """
    cert_file = os.environ.get("SSL_CERT_FILE")
    cert_dir = os.environ.get("SSL_CERT_DIR")

    verify: ssl.SSLContext | bool = True
    if cert_file:
        verify = ssl.create_default_context(cafile=cert_file)
    elif cert_dir:
        verify = ssl.create_default_context(capath=cert_dir)

    return {
        "trust_env": False,
        "verify": verify,
        "follow_redirects": False,
    }


def _strict_content_length(response: httpx.Response) -> int | None:
    values = response.headers.get_list("content-length")
    if not values:
        return None
    if len(values) != 1:
        raise BoundedHTTPResponseInvalid()
    value = values[0].strip()
    if not value.isascii() or not value.isdecimal():
        raise BoundedHTTPResponseInvalid()
    if len(value) > 20:
        raise BoundedHTTPResponseTooLarge()
    return int(value)


def _require_identity_encoding(response: httpx.Response) -> None:
    values = response.headers.get_list("content-encoding")
    if not values:
        return
    if len(values) != 1 or values[0].strip().lower() != "identity":
        raise BoundedHTTPResponseInvalid()


def _read_json_response(
    response: httpx.Response,
    *,
    max_response_bytes: int,
):
    declared = _strict_content_length(response)
    if declared is not None and declared > max_response_bytes:
        raise BoundedHTTPResponseTooLarge()
    _require_identity_encoding(response)

    body = bytearray()
    chunk_count = 0
    for chunk in response.iter_raw(chunk_size=_READ_CHUNK_BYTES):
        if not isinstance(chunk, bytes):
            raise BoundedHTTPResponseInvalid()
        if not chunk:
            continue
        chunk_count += 1
        if chunk_count > _MAX_RESPONSE_CHUNKS:
            raise BoundedHTTPResponseTooLarge()
        if len(body) + len(chunk) > max_response_bytes:
            raise BoundedHTTPResponseTooLarge()
        body.extend(chunk)

    return loads_strict_json(body)


def _safe_request() -> httpx.Request:
    return httpx.Request("POST", _SAFE_ERROR_URL)


def _raise_sanitized_httpx_error(exc: httpx.HTTPError) -> None:
    """Preserve retry-relevant HTTPX types without retaining URL/body data."""
    request = _safe_request()
    if isinstance(exc, httpx.HTTPStatusError):
        status = int(exc.response.status_code) if exc.response is not None else 500
        response = httpx.Response(status, request=request)
        raise httpx.HTTPStatusError(
            "Model service returned an HTTP error",
            request=request,
            response=response,
        ) from None
    if isinstance(exc, httpx.TimeoutException):
        raise httpx.TimeoutException(
            "Model service timed out", request=request
        ) from None
    if isinstance(exc, httpx.ProxyError):
        raise httpx.ProxyError(
            "Model service proxy failure", request=request
        ) from None
    if isinstance(exc, httpx.NetworkError):
        raise httpx.NetworkError(
            "Model service network failure", request=request
        ) from None
    if isinstance(exc, httpx.RemoteProtocolError):
        raise httpx.RemoteProtocolError(
            "Model service protocol failure", request=request
        ) from None
    if isinstance(exc, httpx.LocalProtocolError):
        raise httpx.LocalProtocolError(
            "Invalid model request protocol", request=request
        ) from None
    if isinstance(exc, httpx.UnsupportedProtocol):
        raise httpx.UnsupportedProtocol(
            "Unsupported model request protocol", request=request
        ) from None
    raise httpx.HTTPError("Model service request failed") from None


def post_json_bounded(
    url: str,
    *,
    json_payload: object,
    timeout: float,
    max_response_bytes: int,
):
    """POST JSON and decode JSON only after a complete bounded raw-body read.

    Ambient proxies stay disabled, redirects stay disabled, HTTPS uses normal
    certificate verification (or the explicitly configured CA), and compressed
    responses are rejected to avoid decompression expansion outside the cap.
    Exceptions never retain the actual URL or response body.
    """
    if (
        isinstance(max_response_bytes, bool)
        or not isinstance(max_response_bytes, int)
        or not 1 <= max_response_bytes <= _MAX_RESPONSE_BYTES
    ):
        raise ValueError("max_response_bytes is outside the supported range")

    try:
        options = direct_httpx_options()
        with httpx.Client(**options) as client:
            with client.stream(
                "POST",
                url,
                json=json_payload,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                return _read_json_response(
                    response,
                    max_response_bytes=max_response_bytes,
                )
    except (
        BoundedHTTPResponseTooLarge,
        BoundedHTTPResponseInvalid,
    ):
        raise
    except httpx.HTTPError as exc:
        _raise_sanitized_httpx_error(exc)
    except (OSError, ssl.SSLError):
        raise BoundedHTTPRequestError() from None
