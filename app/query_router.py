"""Deterministic query routing for retrieval (no LLM and no runtime agents).

The router classifies a question by intent and subject, chooses the preferred
source order, and provides search terms used for transparent reranking.
"""
from __future__ import annotations

import re
from typing import Dict, List


ENTITIES: Dict[str, List[str]] = {
    "JOIN / grain": ["join", "fan-out", "fanout", "grain", "кардинальн", "размнож", "дубл"],
    "инкрементальная загрузка": ["инкремент", "checkpoint", "high-water", "watermark", "overlap", "late update"],
    "BI release": ["выпуст", "релиз", "release", "releases", "rollback", "приёмк", "acceptance"],
    "условная агрегация": ["условн", "агрегац", "case when", "предрасч"],
    "сортировка периодов": ["сортир", "месяц", "период", "квартал", "calendar"],
    "модель данных": ["модел", "цикл", "связ", "звезд", "снежин", "bridge"],
    "Set Analysis": ["set analysis", "сет анализ", "сет-анализ", "filter context"],
    "фильтр": ["фильтр"],
    "сводная таблица": ["сводн", "pivot"],
    "линейный график": ["линейн", "график", "диаграм"],
    "опорные линии / нормы": ["опорн", "коридор", "норм"],
    "KPI-карточка": ["карточк", "kpi"],
    "AGGR": ["aggr"],
    "PIX Meta": ["meta", "мета", "формул", "выраж"],
    "накопительный итог": ["накопит", "нараст"],
    "ClickHouse / источник": ["clickhouse", "клик", "витрин", "источник", "хранилищ", "dwh"],
    "RLS / секционирование": ["rls", "секцион", "section"],
    "условная подсветка": ["подсвет", "цвет", "форматир"],
}

_QV_TERMS = ["qlik", "qlikview", "set analysis", "сет анализ", "alternate state"]
_TRANSLATE = ["перенест", "перенос", "миграц", "аналог", "из qv", "из qlik", "qlik"]
_TROUBLE = ["не работает", "ошибк", "сломал", "почему", "не считает", "не сходит", "падает", "баг"]
_DEFINITION = ["что такое", "что это", "что значит", "определени", "объясни", "расскажи"]
_DOMAIN_ANCHORS = [
    "pix", "pix bi", "пикс би", "qlik", "qlikview", "bi", "dashboard", "дашборд",
    "sql", "dwh", "etl", "clickhouse",
]
_STANDALONE_BI_TERMS = {
    "set analysis", "сет анализ", "сет-анализ", "alternate state", "aggr",
    "clickhouse", "rls", "kpi", "pivot", "инкремент",
}
_EXPLICIT_PLATFORM_ANCHORS = [
    "pix", "пикс би", "qlik", "qlikview", "bi", "sql", "dwh", "etl",
    "dashboard", "дашборд", "clickhouse",
]


def _term_matches(query: str, term: str) -> bool:
    """Match English terms at token boundaries and Cyrillic stems by prefix."""
    normalized = term.casefold()
    if re.fullmatch(r"[a-z0-9][a-z0-9 _/.-]*", normalized):
        return bool(
            re.search(
                rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])",
                query,
            )
        )
    return normalized in query


def _has(query: str, terms: List[str]) -> bool:
    return any(_term_matches(query, term) for term in terms)


def is_source_inventory_question(question: str) -> bool:
    """Recognize provenance/meta questions without hijacking data-source design."""
    query = question.casefold()
    kb_anchor = any(
        marker in query
        for marker in ("kb", "knowledge base", "базе знаний", "базы знаний", "база знаний")
    )
    if "сло" in query and kb_anchor:
        return True
    if "источник" not in query:
        return False
    # "Sources used to build a dashboard" is a data-lineage question.  Source
    # inventory is a separate meta intent and therefore requires an explicit
    # anchor to this answer or to the local knowledge base.
    if not ("ответ" in query or kb_anchor):
        return False
    return "использован" in query or any(
        marker in query for marker in ("какие", "какой", "покажи", "перечисл", "источник")
    )


def is_unknown_dashboard_lineage_question(question: str) -> bool:
    """Detect lineage questions that require dashboard-specific metadata."""
    query = question.casefold()
    return (
        "источник" in query
        and "использован" in query
        and _has(query, ["dashboard", "дашборд", "отчёт", "отчет"])
        and not is_source_inventory_question(question)
    )


class QueryRouter:
    """Map a question to an explicit retrieval plan."""

    def route(self, question: str) -> Dict:
        query = question.lower()

        if is_source_inventory_question(question):
            return {
                "intent": "sources",
                "entities": [],
                "entity_label": None,
                "prefer": None,
                "primary_order": [],
                "boost_terms": [],
                "rationale": "Мета-вопрос: показать слои знаний, использованные для ответа.",
            }

        if is_unknown_dashboard_lineage_question(question):
            return {
                "intent": "lineage",
                "entities": [],
                "entity_label": "источники конкретного дашборда",
                "prefer": None,
                "primary_order": [],
                "boost_terms": [],
                "domain_anchored": True,
                "subject_specific": False,
                "abstain": True,
                "documentation_requested": False,
                "vendor_documentation_requested": False,
                "documentation_vendor": None,
                "rationale": (
                    "BI-контекст распознан, но lineage конкретного дашборда отсутствует "
                    "в публичной синтетической базе. Система воздерживается от догадки."
                ),
            }

        entity_label = None
        boost_terms: List[str] = []
        best_matched: List[str] = []
        best_match_count = 0
        for label, stems in ENTITIES.items():
            matched = [stem for stem in stems if _term_matches(query, stem)]
            if len(matched) > best_match_count:
                entity_label = label
                best_match_count = len(matched)
                # Add the full synonym set for the single best-scoring entity.
                # Mixing every broad match made generic words such as "витрина"
                # overpower the subject actually named by the user.
                boost_terms = stems
                best_matched = matched

        standalone_signal = any(
            term in _STANDALONE_BI_TERMS for term in best_matched
        )
        entity_combination = (
            (entity_label == "условная агрегация" and best_match_count >= 2)
            or (entity_label == "инкрементальная загрузка" and best_match_count >= 2)
            or (entity_label == "JOIN / grain" and best_match_count >= 2)
            or (
                entity_label == "JOIN / grain"
                and _has(query, ["витрин", "таблиц", "данн"])
            )
            or (
                entity_label == "модель данных"
                and sum(
                    term in {"цикл", "связ", "звезд", "снежин", "bridge"}
                    for term in best_matched
                ) >= 2
            )
        )
        domain_anchored = (
            _has(query, _DOMAIN_ANCHORS) or standalone_signal or entity_combination
        )
        subject_specific = bool(entity_label) and (
            _has(query, _EXPLICIT_PLATFORM_ANCHORS)
            or standalone_signal
            or entity_combination
        )

        documentation_requested = _has(query, ["документац", "мануал", "в справк"])
        has_pix_vendor = _has(query, ["pix", "пикс би"])
        has_qlik_vendor = _has(query, ["qlik", "qlikview"])
        if has_pix_vendor and not has_qlik_vendor:
            documentation_vendor = "PIX BI"
        elif has_qlik_vendor and not has_pix_vendor:
            documentation_vendor = "QlikView"
        elif has_pix_vendor and has_qlik_vendor:
            documentation_vendor = "PIX BI / QlikView"
        else:
            documentation_vendor = None
        vendor_documentation_requested = documentation_requested and (
            documentation_vendor is not None
            or _has(query, ["официальн", "vendor", "вендор"])
        )
        if _has(query, _TRANSLATE):
            intent = "translation"
        elif _has(query, _DEFINITION) or documentation_requested:
            intent = "definition"
        elif _has(query, _TROUBLE):
            intent = "troubleshoot"
        else:
            intent = "howto"

        if intent == "definition":
            primary_order = ["pixbi_documentation", "project_guidance", "community_recipe", "synthetic_recipe", "community_case", "synthetic_case"]
            prefer = "docs"
        else:
            primary_order = ["community_recipe", "synthetic_recipe", "community_case", "synthetic_case", "pixbi_documentation", "project_guidance"]
            prefer = "docs" if documentation_requested else None

        entity_text = f"«{entity_label}»" if entity_label else "тема не распознана точно"
        intent_names = {
            "definition": "определение",
            "translation": "перенос QlikView→PIX",
            "howto": "как сделать",
            "troubleshoot": "разбор проблемы",
            "sources": "обзор источников",
        }
        if domain_anchored and subject_specific:
            rationale = (
                f"Тип запроса: {intent_names.get(intent, intent)}; сущность: {entity_text}; "
                "источники ранжированы по маршрутизированной лексической релевантности "
                "(BM25; при наличии embeddings — с RRF); "
                "тип источника учитывается только при близкой релевантности."
            )
        elif not domain_anchored:
            rationale = (
                f"Тип запроса: {intent_names.get(intent, intent)}; BI-контекст не подтверждён. "
                "Поиск остановлен, чтобы не подменять ответ случайным совпадением терминов."
            )
        else:
            rationale = (
                f"Тип запроса: {intent_names.get(intent, intent)}; BI-контекст распознан, "
                "но предмет не входит в словарь маршрутизатора. Поэтому требуется не "
                "менее двух значимых лексических совпадений; иначе система воздержится "
                "от ответа."
            )
        return {
            "intent": intent,
            "entities": list(dict.fromkeys(boost_terms)),
            "entity_label": entity_label,
            "prefer": prefer,
            "primary_order": primary_order,
            "boost_terms": list(dict.fromkeys(boost_terms)),
            "domain_anchored": domain_anchored,
            "subject_specific": subject_specific,
            "documentation_requested": documentation_requested,
            "vendor_documentation_requested": vendor_documentation_requested,
            "documentation_vendor": documentation_vendor,
            "rationale": rationale,
        }
