"""Сборка структурированного ответа из найденных recipe/case/doc (без LLM).

Источники маркируются source_type. Если есть и рецепт, и документация PIX — оба в sources.
"""
from __future__ import annotations
import re
from typing import List, Dict

from app.query_router import is_source_inventory_question

_MARK = {"confirmed": "✅", "likely": "🔶", "unverified": "❌", "documentation": "📘", "internal_rule": "📐"}
_RECIPE_TYPES = {"community_recipe", "synthetic_recipe"}
_CASE_TYPES = {"community_case", "synthetic_case"}
_GUIDANCE_TYPES = {"pixbi_documentation", "project_guidance"}

# Константа предупреждения «нет источников» — используется в main.py для точной фильтрации
NO_SOURCES_WARNING = "Нет источников — ответ не сформирован."


def _split_list(text: str, limit: int = 4) -> List[str]:
    if not text:
        return []
    parts = re.split(r"(?:;|\.\s|\n|·)", text)
    out = []
    for p in parts:
        p = p.strip(" .;-—·")
        if len(p) >= 4 and p not in out:
            out.append(p)
    return out[:limit]


def _dedup_sources(srcs: List[Dict]) -> List[Dict]:
    seen = set()
    out = []
    for s in srcs:
        key = (s["id"], s["source_type"])
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


class AnswerComposer:
    def __init__(self, index_by_id: Dict[str, Dict]):
        self.index_by_id = index_by_id

    # ---- вспомогательное: источник из найденного hit ----
    def _src(self, hit: Dict, relation: str = "supporting") -> Dict:
        return {"id": hit["id"], "title": hit["title"], "source_type": hit["source_type"],
                "source_category": hit.get("source_category"),
                "synthetic": hit.get("source_category") == "synthetic_demo",
                "confidence": hit["confidence"], "ref": hit["ref"],
                "relation": relation}

    def _related_case_sources(self, hit: Dict) -> List[Dict]:
        return [
            self._src(source, relation="lineage")
            for source in hit.get("_based_sources", [])
        ]

    def _relevant_support(self, hits: List[Dict]) -> List[Dict]:
        """Keep additional answer material inside the primary relevance band."""
        if not hits:
            return []
        top = max(float(hit.get("_relevance", hit.get("score", 0))) for hit in hits)
        if top <= 0:
            return hits[:1]
        return [
            hit for hit in hits
            if float(hit.get("_relevance", hit.get("score", 0))) >= top * 0.55
        ]

    def compose(self, question: str, hits: List[Dict], plan: Dict = None) -> Dict:
        plan = plan or {}
        if plan.get("intent") == "sources" or is_source_inventory_question(question):
            return self._stamp(self._sources_overview(hits), plan)
        if not hits:
            return self._stamp(self._no_answer(question, plan), plan)

        q = question.lower()
        doc_intent = (plan.get("prefer") == "docs") or ("документац" in q) or ("мануал" in q) or ("в справк" in q)
        broad = doc_intent or plan.get("intent") == "definition" or any(
            p in q for p in ("что такое", "что это", "как работает", "какие", "объясни", "расскажи"))

        support_hits = self._relevant_support(hits)
        recipe_hits = [h for h in support_hits if h["source_type"] in _RECIPE_TYPES]

        # Retrieval already combines entity match, weighted BM25 and an optional
        # same-band source preference. Source type must not override relevance.
        primary = hits[0]

        if primary["source_type"] in _RECIPE_TYPES:
            ans = self._from_recipe(primary)
        elif primary["source_type"] in _CASE_TYPES:
            ans = self._from_case(primary)
        else:
            ans = self._from_doc(primary, excerpt=1000 if doc_intent else 700)

        if plan.get("intent") == "translation" and primary["source_type"] in _CASE_TYPES:
            item = primary.get("_item", {})
            legacy = (item.get("qv_analog") or "Исходное поведение нужно зафиксировать на контрольном срезе.").strip()
            target = ans["answer"].strip()
            checks = "; ".join(ans.get("qa_checklist", [])[:3])
            ans["answer"] = (
                f"Исходная семантика QlikView:\n{legacy}\n\n"
                f"Целевой шаблон реализации:\n{target}\n\n"
                f"Проверка эквивалентности:\n{checks}"
            )

        see_also_hits = []
        if broad:
            see_also_hits = [
                hit for hit in support_hits if hit["id"] != primary["id"]
            ][:3]

        # Every record whose content or title is rendered is also exposed in
        # the structured source list. Recipe ``based_on`` rows remain explicit
        # lineage for derived guidance.
        sources = [self._src(primary, relation="primary")]
        if primary["source_type"] in _RECIPE_TYPES:
            sources += self._related_case_sources(primary)
        if primary["source_type"] not in _RECIPE_TYPES and recipe_hits:
            sources += [self._src(recipe, relation="supporting") for recipe in recipe_hits]
        sources += [self._src(hit, relation="related") for hit in see_also_hits]
        ans["sources"] = _dedup_sources(sources)

        confidence_order = {"unverified": 0, "likely": 1, "confirmed": 2,
                            "documentation": 2, "internal_rule": 2}
        evidence_confidences = [
            source.get("confidence", "unverified") for source in ans["sources"]
        ]
        if evidence_confidences:
            weakest = min(
                evidence_confidences,
                key=lambda value: confidence_order.get(value, 0),
            )
            if confidence_order.get(weakest, 0) < confidence_order.get(ans["confidence"], 0):
                ans["confidence"] = weakest
                ans["confidence_marker"] = _MARK.get(weakest, "🔶")

        # расширяем ответ, чтобы не был узким: практические рецепты по теме + «связанные материалы»
        extra_txt = ""
        if primary["source_type"] not in _RECIPE_TYPES and recipe_hits:
            extra_txt += self._related_recipes_text(recipe_hits[:2])
        if see_also_hits:
            extra_txt += self._see_also_text(
                [primary, *see_also_hits], used_id=primary["id"], limit=3
            )
        if extra_txt:
            ans["answer"] = ans["answer"].rstrip() + extra_txt

        warnings = []
        if ans["confidence"] == "unverified":
            warnings.append("Ответ основан на неподтверждённом обсуждении — проверьте перед применением.")
        ans["warnings"] = warnings
        return self._stamp(ans, plan)

    def _stamp(self, ans: Dict, plan: Dict) -> Dict:
        """Добавить в ответ классификацию запроса и обоснование retrieval."""
        if plan:
            ans["intent"] = plan.get("intent")
            ans["retrieval_rationale"] = plan.get("rationale")
        return ans

    def _pick_by_plan(self, hits: List[Dict], plan: Dict) -> Dict:
        """Compatibility shim: retrieval order is the relevance authority."""
        return hits[0]

    def _related_recipes_text(self, recipe_hits: List[Dict]) -> str:
        lines = ["\n\n— Практические рецепты по теме:"]
        for h in recipe_hits:
            item = h.get("_item") or {}
            extra = item.get("extra") if isinstance(item, dict) else {}
            extra = extra if isinstance(extra, dict) else {}
            fields = extra.get("fields")
            fields = fields if isinstance(fields, dict) else {}
            sa = (
                fields.get("short_answer")
                or item.get("solution")
                or h.get("context_summary")
                or h.get("title")
                or ""
            ).strip()
            sa = re.split(r"(?<=[.!?])\s", sa)[0][:170]
            lines.append(f"• {h['title']} — {sa}")
        return "\n".join(lines)

    def _see_also_text(self, hits: List[Dict], used_id: str, limit: int = 3) -> str:
        labels = {"community_recipe": "Recipe", "synthetic_recipe": "Synthetic recipe",
                  "community_case": "Case", "synthetic_case": "Synthetic case",
                  "pixbi_documentation": "PIX BI Docs", "project_guidance": "Project guide"}
        seen = {used_id}
        lines = []
        for h in hits:
            if h["id"] in seen:
                continue
            seen.add(h["id"])
            lines.append(f"• [{labels.get(h['source_type'], 'src')}] {h['title']}")
            if len(lines) >= limit:
                break
        return ("\n\n— Связанные материалы:\n" + "\n".join(lines)) if lines else ""

    # ---- сборка из рецепта ----
    def _from_recipe(self, hit: Dict) -> Dict:
        extra = hit.get("_item", {}).get("extra", {})
        f = extra.get("fields") if isinstance(extra, dict) else None
        if not isinstance(f, dict):
            f = {}
        example = extra.get("example", "") or hit.get("_item", {}).get("example", "")
        short = f.get("short_answer", "").strip()
        expl = f.get("explanation", "").strip()
        answer = short or (hit.get("_item", {}).get("solution") or "").strip()
        if expl:
            answer += "\n\n" + expl
        if example:
            answer += "\n\nПример:\n```\n" + example + "\n```"
        risks = _split_list(f.get("common_mistakes", "")) or _split_list(f.get("version_notes", ""))
        if not risks:
            risks = ["Особых ограничений в рецепте нет — сверяйте на своей версии целевой BI-платформы."]
        vnotes = _split_list(f.get("version_notes", "") or hit.get("_item", {}).get("version_notes", ""), limit=3)
        qa = _split_list(f.get("verification", ""), limit=3)
        qa += ["Сверить результат с прямым запросом к системе-источнику (source of truth).",
               "Проверить поведение на вашей версии целевой BI-платформы."]
        return {
            "answer": answer,
            "confidence": hit["confidence"],
            "confidence_marker": _MARK.get(hit["confidence"], "🔶"),
            "version_notes": vnotes,
            "risks": risks,
            "clarify": self._clarify(code=bool(example)),
            "qa_checklist": list(dict.fromkeys(qa))[:5],
            "used_user_context": False,
        }

    # ---- сборка из кейса ----
    def _from_case(self, hit: Dict) -> Dict:
        extra = hit["_item"]["extra"]
        sec = extra.get("sections")
        if sec is None:
            # Canonical columns are the contract. ``extra.sections`` enriches
            # public cards but must never be required for a useful answer.
            solution = (hit["_item"].get("solution") or hit["_item"].get("problem") or "").strip()
            return {
                "answer": solution or f"{hit['title']}. Подробности в карточке источника.",
                "confidence": hit["confidence"],
                "confidence_marker": _MARK.get(hit["confidence"], "🔶"),
                "version_notes": _split_list(hit["_item"].get("version_notes", ""), 3),
                "risks": ["Каноническая запись не содержит отдельного списка рисков; проверьте допущения на своих данных."],
                "clarify": self._clarify(code=bool(hit["_item"].get("example"))),
                "qa_checklist": ["Сверить с прямым запросом к источнику.", "Проверить на вашей версии целевой BI-платформы."],
                "used_user_context": False,
            }
        example = extra.get("example", "") or hit["_item"].get("example", "")
        answer = (sec.get("solution", "") or hit["_item"].get("solution", "") or sec.get("problem", "") or hit["_item"].get("problem", "")).strip()
        if example:
            answer += "\n\nПример:\n```\n" + example + "\n```"
        return {
            "answer": answer,
            "confidence": hit["confidence"],
            "confidence_marker": _MARK.get(hit["confidence"], "🔶"),
            "version_notes": _split_list(sec.get("version notes", "") or hit["_item"].get("version_notes", ""), 3),
            "risks": _split_list(sec.get("risks / limitations", "")) or _split_list(sec.get("risks", "")) or ["См. version notes / verification."],
            "clarify": self._clarify(code=bool(example)),
            "qa_checklist": (_split_list(sec.get("verification checklist", ""), 3) or _split_list(sec.get("verification", ""), 3)) +
                            ["Сверить с прямым запросом к источнику.", "Проверить на вашей версии PIX BI."],
            "used_user_context": False,
        }

    # ---- сборка из документации PIX BI ----
    def _from_doc(self, hit: Dict, excerpt: int = 700) -> Dict:
        section = hit["_item"]["extra"].get("section", "").strip()
        body = section[:excerpt].rstrip()
        is_vendor_doc = hit.get("source_type") == "pixbi_documentation"
        layer_label = "вендорской документации" if is_vendor_doc else "правил проекта"
        answer = f"Из слоя {layer_label} ({hit['title']}):\n\n{body}"
        return {
            "answer": answer,
            "confidence": hit["confidence"],
            "confidence_marker": _MARK.get(hit["confidence"], "🔶"),
            "version_notes": _split_list(
                hit.get("_item", {}).get("version_notes", ""), 3
            ),
            "risks": [
                "Фрагмент документации — проверьте актуальность для вашей версии целевой BI-платформы."
                if is_vendor_doc
                else "Правило синтетического demo-проекта не является утверждением о возможностях PIX BI."
            ],
            "clarify": self._clarify(code=False),
            "qa_checklist": ["Сверить с поведением в вашей версии целевой BI-платформы.",
                             "При расчётах — сверить цифры с прямым запросом к источнику."],
            "used_user_context": False,
        }

    def _clarify(self, code: bool) -> List[str]:
        out = ["Уточните в вопросе имена полей, версии платформ и релевантный фрагмент QV/SQL."]
        if code:
            out.append("Пришлите текст вашей формулы/настройки визуализации — уточним перенос.")
        return out

    def _sources_overview(self, hits: List[Dict]) -> Dict:
        by_type: Dict[str, Dict] = {}
        for h in hits:
            by_type.setdefault(h["source_type"], h)
        layer_names = {
            "community_recipe": "Практические рецепты",
            "community_case": "Нормализованные кейсы",
            "pixbi_documentation": "Разрешённые разделы vendor-документации",
            "synthetic_recipe": "Синтетические demo-рецепты",
            "synthetic_case": "Синтетические demo-кейсы",
            "project_guidance": "Синтетические правила проекта",
        }
        lines = ["Ответы собираются из локального слоя знаний проекта (НЕ из Telegram в runtime):"]
        sources = []
        for t, label in layer_names.items():
            h = by_type.get(t)
            mark = "✅ есть" if h else "—"
            lines.append(f"• {label}: {mark}")
            if h:
                sources.append(self._src(h, relation="inventory"))
        overview_confidences = [source["confidence"] for source in sources]
        overview_confidence = "unverified" if "unverified" in overview_confidences else "likely"
        return {
            "answer": "\n".join(lines),
            "sources": _dedup_sources(sources),
            "confidence": overview_confidence,
            "confidence_marker": _MARK[overview_confidence],
            "version_notes": [],
            "risks": [],
            "clarify": ["Задайте конкретный вопрос по миграции — каждый ответ покажет фактически использованные записи."],
            "qa_checklist": ["Источники у каждого ответа видны в блоке Sources с типом и confidence."],
            "used_user_context": False,
            "warnings": [],
        }

    def _no_answer(self, question: str, plan: Dict | None = None) -> Dict:
        plan = plan or {}
        if plan.get("vendor_documentation_requested"):
            vendor = plan.get("documentation_vendor") or "запрошенного вендора"
            answer = (
                f"В публичном синтетическом наборе нет документации {vendor} "
                "по этому вопросу. Я не подменяю запрошенный вендорский источник "
                "синтетическим demo-кейсом."
            )
            warnings = [
                "Запрошенный слой вендорской документации отсутствует в публичном demo-наборе."
            ]
        else:
            answer = "Не нашёл релевантного рецепта или кейса в локальной базе знаний под этот вопрос."
            warnings = [NO_SOURCES_WARNING]
        return {
            "answer": answer,
            "sources": [],
            "confidence": "unverified",
            "confidence_marker": "❌",
            "version_notes": [],
            "risks": [],
            "clarify": ["Переформулируйте вопрос ближе к темам: Set Analysis, grain/JOIN, инкрементальная загрузка, модель данных или BI-релиз.",
                        "Добавьте в вопрос конкретные поля, версию и симптом."],
            "qa_checklist": [],
            "used_user_context": False,
            "warnings": warnings,
        }
