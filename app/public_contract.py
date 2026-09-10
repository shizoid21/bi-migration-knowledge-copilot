"""Shared fail-closed contract for records exposed by the public demo."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

PUBLIC_SOURCE_TYPES = frozenset(
    {
        "synthetic_case",
        "synthetic_recipe",
        "project_guidance",
    }
)
PUBLIC_CONFIDENCE_LEVELS = frozenset({"likely", "unverified"})


def _field(record: Mapping[str, Any], name: str) -> Any:
    """Read dicts and sqlite3.Row objects through the same narrow interface."""
    try:
        return record[name]
    except (KeyError, IndexError, TypeError):
        return None


def _extra_object(record: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = _field(record, "extra")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def public_synthetic_record_error(record: Mapping[str, Any]) -> str | None:
    """Return a safe validation error, or ``None`` for a public demo record."""
    record_id = str(_field(record, "id") or "record")
    extra = _extra_object(record)
    if extra is None or extra.get("synthetic") is not True:
        return f"{record_id} is not marked as synthetic"
    if _field(record, "source_category") != "synthetic_demo":
        return f"{record_id} is not classified as synthetic_demo"
    if _field(record, "source_type") not in PUBLIC_SOURCE_TYPES:
        return (
            f"{record_id} has a disallowed public source_type; "
            f"expected one of {sorted(PUBLIC_SOURCE_TYPES)}"
        )
    if extra.get("evidence_level") != "illustrative":
        return f"{record_id} must declare evidence_level=illustrative"
    if extra.get("review_status") != "synthetic_tested":
        return f"{record_id} must declare review_status=synthetic_tested"
    if _field(record, "confidence") not in PUBLIC_CONFIDENCE_LEVELS:
        return (
            f"{record_id} has a disallowed public confidence; "
            f"expected one of {sorted(PUBLIC_CONFIDENCE_LEVELS)}"
        )
    if _field(record, "source_url") not in (None, ""):
        return f"{record_id} must not contain a source URL"
    if not str(_field(record, "ref") or "").startswith("sample://"):
        return f"{record_id} must use a sample:// reference"
    return None


def is_public_synthetic_record(record: Mapping[str, Any]) -> bool:
    """Classify one record without leaking which private marker failed."""
    return public_synthetic_record_error(record) is None
