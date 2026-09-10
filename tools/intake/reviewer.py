from __future__ import annotations
from typing import Optional

from tools.intake.extractor import normalize_draft

_FIELDS = [
    ("title",         "Название"),
    ("confidence",    "Достоверность"),
    ("problem",       "Проблема"),
    ("solution",      "Решение"),
    ("example",       "Пример"),
    ("qv_analog",     "Аналог QV"),
    ("version_notes", "Версии"),
    ("risks",         "Риски"),
]
_SEP = "─" * 62


def format_draft(draft: dict) -> str:
    """Render the complete normalized values which approval would persist."""
    normalized = normalize_draft(draft)
    lines = [_SEP]
    for key, label in _FIELDS:
        val = normalized[key]
        if val:
            lines.append(f"  {label}: {val}")
    lines.append(_SEP)
    return "\n".join(lines)


def review_draft(draft: dict, auto: bool = False) -> Optional[dict]:
    """Показать draft и получить решение оператора.

    auto=True: автоодобрение без ввода.
    Возвращает draft (одобрен) или None (явно отклонён оператором).
    Raises SystemExit(0) при вводе 'q'.
    """
    normalized = normalize_draft(draft)
    if auto:
        print("  [auto] Одобрено автоматически.")
        return normalized
    print(format_draft(normalized))
    while True:
        choice = input("  [a]одобрить / [r]отклонить / [q]выйти: ").strip().lower()
        if choice == "a":
            return normalized
        if choice == "r":
            return None
        if choice == "q":
            raise SystemExit(0)
        print("  Введи a, r или q.")
