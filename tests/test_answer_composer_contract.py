from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.compose.answer_composer import AnswerComposer
from app.schemas import AnswerObject


def _canonical_hit(**overrides):
    hit = {
        "id": "CASE-1",
        "title": "Canonical case",
        "confidence": "likely",
        "score": 3.0,
        "source_type": "synthetic_case",
        "source_category": "synthetic_demo",
        "ref": "sample://CASE-1",
        "_relevance": 3.0,
        "_based_sources": [],
        "_item": {
            "extra": {"synthetic": True},
            "problem": "Canonical problem",
            "solution": "Canonical solution survives without extra.sections.",
            "example": "",
            "qv_analog": "",
            "version_notes": "Version-independent.",
        },
    }
    hit.update(overrides)
    return hit


def test_canonical_columns_are_sufficient_without_extra_sections():
    answer = AnswerComposer({}).compose("question", [_canonical_hit()])

    assert "Canonical solution" in answer["answer"]
    assert answer["version_notes"] == ["Version-independent"]
    assert answer["sources"][0]["synthetic"] is True


def test_recipe_emits_materialized_based_on_provenance():
    recipe = _canonical_hit(
        id="RCP-1",
        source_type="synthetic_recipe",
        _item={
            "extra": {
                "synthetic": True,
                "fields": {"short_answer": "Use the tested recipe."},
                "based_on_cases": ["CASE-1"],
            },
            "problem": "",
            "solution": "",
            "example": "",
            "qv_analog": "",
            "version_notes": "",
        },
        _based_sources=[_canonical_hit()],
    )

    answer = AnswerComposer({}).compose("question", [recipe])

    assert [source["id"] for source in answer["sources"]] == ["RCP-1", "CASE-1"]
    assert [source["relation"] for source in answer["sources"]] == [
        "primary", "lineage"
    ]


def test_answer_contract_rejects_malformed_payload():
    with pytest.raises(ValidationError):
        AnswerObject.model_validate({"not": "the advertised contract"})


def test_supporting_recipe_without_enrichment_fields_uses_canonical_columns():
    primary = _canonical_hit()
    recipe = _canonical_hit(
        id="RCP-2",
        title="Canonical recipe",
        source_type="synthetic_recipe",
        score=2.0,
        _relevance=2.0,
        _item={
            "extra": {"synthetic": True},
            "problem": "",
            "solution": "Canonical recipe solution.",
            "example": "",
            "qv_analog": "",
            "version_notes": "",
        },
    )

    answer = AnswerComposer({}).compose("question", [primary, recipe])

    assert "Canonical recipe solution" in answer["answer"]
    assert {source["id"] for source in answer["sources"]} == {"CASE-1", "RCP-2"}
