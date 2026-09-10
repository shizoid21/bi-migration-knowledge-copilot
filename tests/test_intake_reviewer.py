from __future__ import annotations
import pytest
from tools.intake.reviewer import format_draft, review_draft

_DRAFT = {
    "title": "IF внутри AGGR запрещён",
    "problem": "SUM(AGGR(IF(...))) ломается",
    "solution": "IF снаружи AGGR",
    "example": "",
    "qv_analog": "",
    "version_notes": "",
    "confidence": "confirmed",
    "risks": "",
}


def test_format_draft_includes_title():
    assert "IF внутри AGGR" in format_draft(_DRAFT)


def test_format_draft_includes_solution():
    assert "IF снаружи AGGR" in format_draft(_DRAFT)


def test_format_draft_skips_empty_fields():
    out = format_draft(_DRAFT)
    assert "Пример:" not in out
    assert "Аналог QV:" not in out


def test_review_draft_auto_returns_draft():
    result = review_draft(_DRAFT, auto=True)
    assert result == _DRAFT


def test_review_draft_interactive_approve(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "a")
    assert review_draft(_DRAFT, auto=False) == _DRAFT


def test_review_draft_interactive_reject(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "r")
    assert review_draft(_DRAFT, auto=False) is None


def test_review_draft_interactive_quit(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "q")
    with pytest.raises(SystemExit):
        review_draft(_DRAFT, auto=False)


def test_review_draft_invalid_then_approve(monkeypatch):
    answers = iter(["x", "a"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert review_draft(_DRAFT, auto=False) == _DRAFT


def test_format_draft_shows_full_normalized_tail_without_truncation():
    tail = "TAIL-MUST-BE-REVIEWED"
    draft = {**_DRAFT, "solution": " x " + ("a" * 250) + tail + " "}
    rendered = format_draft(draft)
    assert tail in rendered
    assert f"x {'a' * 250}{tail}" in rendered


def test_auto_review_does_not_log_draft_content(capsys):
    review_draft(_DRAFT, auto=True)
    assert _DRAFT["title"] not in capsys.readouterr().out
